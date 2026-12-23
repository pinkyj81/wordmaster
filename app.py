from flask import Flask, render_template, request, jsonify, send_file, session, redirect, url_for
from flask_sqlalchemy import SQLAlchemy
from sqlalchemy import text
from typing import Any
from datetime import datetime, timezone, timedelta
from gtts import gTTS
from functools import wraps
from urllib.parse import quote_plus
import io
import uuid
import json
import os
import re
import pyodbc

# 한국 시간대 설정 (UTC+9)
KST = timezone(timedelta(hours=9))

def now_kst():
    """한국 시간대 기준 현재 시간 반환"""
    return datetime.now(KST).isoformat(timespec='seconds')


def normalize_test_title(value: Any) -> str:
    title = str(value or '').strip().lower()
    if not title:
        return ''
    title = (
        title.replace('’', "'")
        .replace('‘', "'")
        .replace('`', "'")
        .replace('“', '"')
        .replace('”', '"')
    )
    title = re.sub(r'\s+', ' ', title)
    numbered = re.match(r'^0*(\d+)\.\s*(.+)$', title)
    if numbered:
        title = f"{int(numbered.group(1))}. {numbered.group(2).strip()}"
    return title.strip()


def normalize_language_value(language_value):
    language = (language_value or 'english').strip().lower()
    aliases = {
        'en': 'english',
        'english': 'english',
        '영어': 'english',
        'ja': 'japanese',
        'jp': 'japanese',
        'japanese': 'japanese',
        'japaness': 'japanese',
        '일본어': 'japanese',
        'zh': 'chinese',
        'zh-cn': 'chinese',
        'chinese': 'chinese',
        '중국어': 'chinese',
    }
    return aliases.get(language, 'english')


def _sql_literal(value: Any) -> str:
    """Return a SQL-safe NVARCHAR literal for legacy ODBC parameter issues."""
    if value is None:
        return "NULL"
    text_value = str(value).replace("'", "''")
    return f"N'{text_value}'"


def ensure_text_language_column():
    try:
        exists = db.session.execute(text("""
            SELECT 1
            FROM INFORMATION_SCHEMA.COLUMNS
            WHERE TABLE_SCHEMA = 'dbo'
              AND TABLE_NAME = 'text_records_rows'
              AND COLUMN_NAME = 'language'
        """)).fetchone()
        if not exists:
            db.session.execute(text("ALTER TABLE text_records_rows ADD language NVARCHAR(50) NULL"))
            db.session.commit()
    except Exception:
        db.session.rollback()

app = Flask(__name__)
app.secret_key = os.urandom(24)  # 세션 암호화 키

# ✅ SQL Server 연결 (SSL 인증서 허용)
def _resolve_db_driver(configured_driver: str) -> str:
    driver = (configured_driver or "").strip()
    if driver:
        return driver

    installed = [d for d in pyodbc.drivers() if "SQL Server" in d]
    for preferred in ("ODBC Driver 18 for SQL Server", "ODBC Driver 17 for SQL Server"):
        if preferred in installed:
            return preferred

    if installed:
        return installed[-1]

    return "ODBC Driver 18 for SQL Server"


DB_SERVER = os.getenv("DB_SERVER", "ms1901.gabiadb.com").strip()
DB_NAME = os.getenv("DB_NAME", "yujincast").strip()
DB_USER = os.getenv("DB_USER", "pinkyj81").strip()
DB_PASSWORD = os.getenv("DB_PASSWORD", "zoskek38!!").strip()
DB_DRIVER = _resolve_db_driver(os.getenv("DB_DRIVER", ""))

def _build_odbc_connection_string() -> str:
    base = (
        f"DRIVER={{{DB_DRIVER}}};"
        f"SERVER={DB_SERVER};"
        f"DATABASE={DB_NAME};"
        f"UID={DB_USER};"
        f"PWD={DB_PASSWORD};"
    )

    # Legacy "SQL Server" driver often fails TLS handshake with Encrypt=yes.
    env_encrypt = (os.getenv("DB_ENCRYPT", "") or "").strip().lower()
    if env_encrypt in {"yes", "true", "1"}:
        encrypt = "yes"
    elif env_encrypt in {"no", "false", "0"}:
        encrypt = "no"
    elif DB_DRIVER.strip().lower() == "sql server":
        encrypt = "no"
    else:
        encrypt = "yes"

    if encrypt == "yes":
        return base + "Encrypt=yes;TrustServerCertificate=yes;"
    return base + "Encrypt=no;"


odbc_connection_string = _build_odbc_connection_string()

app.config['SQLALCHEMY_DATABASE_URI'] = "mssql+pyodbc:///?odbc_connect=" + quote_plus(odbc_connection_string)
app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False
app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
    "pool_pre_ping": True,
}
db = SQLAlchemy(app)

ACCESS_LOG_TABLE_READY = False


def ensure_access_log_table() -> None:
    """Create access log table on ms1901 DB if it does not exist."""
    global ACCESS_LOG_TABLE_READY
    if ACCESS_LOG_TABLE_READY:
        return

    try:
        db.session.execute(text("""
            IF OBJECT_ID('dbo.log_records', 'U') IS NULL
            BEGIN
                CREATE TABLE dbo.log_records (
                    log_id NVARCHAR(64) NOT NULL PRIMARY KEY,
                    user_name NVARCHAR(255),
                    page_name NVARCHAR(500) NOT NULL,
                    access_time DATETIMEOFFSET NOT NULL
                        CONSTRAINT DF_log_records_access_time
                        DEFAULT DATEADD(hour, 9, SYSUTCDATETIME())
                );
            END
            ELSE
            BEGIN
                IF NOT EXISTS (
                    SELECT 1 FROM INFORMATION_SCHEMA.COLUMNS 
                    WHERE TABLE_NAME = 'log_records' AND COLUMN_NAME = 'user_name'
                )
                BEGIN
                    ALTER TABLE dbo.log_records ADD user_name NVARCHAR(255)
                END
            END
        """))
        db.session.commit()
        ACCESS_LOG_TABLE_READY = True
    except Exception:
        db.session.rollback()


def _write_access_log() -> None:
    # 페이지 접속 기록만 남기고 API/정적 파일은 제외한다.
    path = (request.path or '').strip()
    if not path:
        return
    if path.startswith('/static') or path.startswith('/api/'):
        return
    if path in {'/favicon.ico'}:
        return

    ensure_access_log_table()
    if not ACCESS_LOG_TABLE_READY:
        return

    page_name = request.full_path if request.query_string else path
    if page_name.endswith('?'):
        page_name = page_name[:-1]

    # 사용자명 가져오기
    user_name = str(request.environ.get('REMOTE_USER') or '').strip()
    if not user_name:
        user_name = str(request.environ.get('LOGON_USER') or '').strip()
    if not user_name:
        user_name = os.getenv('USERNAME', 'unknown').strip()

    log_id_literal = _sql_literal(str(uuid.uuid4()))
    user_literal = _sql_literal(user_name)
    page_literal = _sql_literal(page_name)

    try:
        db.session.execute(text(f"""
            INSERT INTO dbo.log_records (log_id, user_name, page_name, access_time)
            VALUES ({log_id_literal}, {user_literal}, {page_literal}, DATEADD(hour, 9, SYSUTCDATETIME()))
        """))
        db.session.commit()
    except Exception:
        db.session.rollback()


@app.after_request
def capture_access_log(response):
    try:
        _write_access_log()
    except Exception:
        # 로그 실패로 사용자 요청은 막지 않는다.
        pass
    return response

# ✅ 사용자 목록 (간단한 구현)
USERS = [
    {"id": "user1", "name": "박영진", "user_id": "박영진", "is_admin": True},
    {"id": "user2", "name": "권혁재", "user_id": "권혁재", "is_admin": False},
    {"id": "user3", "name": "권유현", "user_id": "권유현", "is_admin": False},
]

# 로그인 드롭다운에 표시할 DB 사용자 최대 수
LOGIN_USER_OPTION_LIMIT = 20

# ✅ 로그인 체크 데코레이터
def login_required(f):
    @wraps(f)
    def decorated_function(*args, **kwargs):
        if 'user_id' not in session:
            return redirect(url_for('login'))
        return f(*args, **kwargs)
    return decorated_function

# ✅ 현재 로그인한 사용자의 출처 목록 가져오기
def get_user_sources():
    """현재 로그인한 사용자가 등록한 출처 목록 반환"""
    if 'user_name' not in session:
        return []
    user_name = session['user_name']
    sources = WordUser.query.filter_by(user_name=user_name).all()
    unique_sources = {s.source for s in sources if s.source}
    return sorted(unique_sources, key=lambda value: value.lower())

# Convenience helper: low-level DBAPI connection context manager
from contextlib import contextmanager

@contextmanager
def get_conn():
    """Yield a raw DBAPI connection from SQLAlchemy's engine.

    Usage:
        with get_conn() as conn:
            cur = conn.cursor()
            cur.execute(...)
            rows = cur.fetchall()
    This mirrors the low-level connection style used in some `Quality/*` scripts.
    """
    conn = db.engine.raw_connection()
    try:
        yield conn
    finally:
        try:
            conn.close()
        except Exception:
            pass


# ✅ WordsRow 모델
class WordsRow(db.Model):
    __tablename__ = 'words_rows'
    id = db.Column(db.String, primary_key=True)
    word = db.Column(db.String, nullable=False)
    meaning = db.Column(db.String, nullable=False)
    is_learned = db.Column(db.Boolean, nullable=True)
    text_id = db.Column(db.String, nullable=True)
    text_title = db.Column(db.String, nullable=True)
    added_at = db.Column(db.String)
    created_at = db.Column(db.String)
    updated_at = db.Column(db.String)
    example = db.Column('sentence', db.String)
    exam_korean = db.Column(db.String)
    language = db.Column(db.String, default='english')
    pronunciation = db.Column(db.String)

# ✅ 시험 문제 모델
class ExamQuestion(db.Model):
    __tablename__ = 'exam_questions'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    category = db.Column(db.String(50), nullable=True)
    number = db.Column(db.Integer, nullable=True)
    question = db.Column(db.String(500), nullable=False)
    choice_a = db.Column(db.String(200), nullable=True)
    choice_b = db.Column(db.String(200), nullable=True)
    choice_c = db.Column(db.String(200), nullable=True)
    choice_d = db.Column(db.String(200), nullable=True)
    answer = db.Column(db.String(1), nullable=False)
    created_at = db.Column(db.DateTime, nullable=True)

# ✅ 학습 문제 모델 (빈칸 채우기)
class ExamAnswer(db.Model):
    __tablename__ = 'exam_answer'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    category = db.Column(db.String(10), nullable=True)
    number = db.Column(db.Integer, nullable=True)
    question = db.Column(db.String, nullable=True)
    correct_word = db.Column(db.String(200), nullable=True)
    meaning = db.Column(db.String(500), nullable=True)

# ✅ 테스트 기록 모델
class TestRecord(db.Model):
    __tablename__ = 'test_records_rows'
    id = db.Column(db.String, primary_key=True)
    test_name = db.Column(db.String)
    total_questions = db.Column(db.Integer)
    correct_answers = db.Column(db.Integer)
    score = db.Column(db.Numeric(5, 2))
    duration = db.Column(db.Integer)
    completed_at = db.Column(db.DateTime)
    test_words = db.Column(db.String)
    created_at = db.Column(db.DateTime)
    user_id = db.Column(db.String(50))

# ✅ 사용자-소스 매핑 모델
class WordUser(db.Model):
    __tablename__ = 'word_users'
    id = db.Column(db.Integer, primary_key=True, autoincrement=True)
    user_name = db.Column(db.String(50), nullable=False)
    source = db.Column(db.String(50), nullable=False)

# ✅ 로그인 페이지
@app.route('/login', methods=['GET', 'POST'])
def login():
    # 고정 사용자 목록만 로그인 선택지로 사용
    static_names = [u['name'] for u in USERS if u.get('name')]
    available_names = sorted(set(static_names), key=lambda value: value.lower())

    if request.method == 'POST':
        selected_name = (request.form.get('user_id') or '').strip()

        if not selected_name:
            return render_template('login.html', users=available_names, error='사용자를 선택하세요.')

        # USERS 리스트에서 관리자 정보 확인 (없으면 일반 사용자)
        static_user = next((u for u in USERS if u['name'] == selected_name), None)
        is_admin = static_user.get('is_admin', False) if static_user else False

        session['user_id'] = f"user_{selected_name}"
        session['user_name'] = selected_name
        session['db_user_id'] = selected_name  # DB에 저장될 user_id (문자열)
        session['is_admin'] = is_admin
        return redirect(url_for('index'))

    return render_template('login.html', users=available_names)

# ✅ 로그아웃
@app.route('/logout')
def logout():
    session.clear()
    return redirect(url_for('login'))

@app.route('/')
@login_required
def index():
    # 사용자가 등록한 출처 목록
    user_sources = get_user_sources()
    
    if not user_sources:
        # 등록된 출처가 없으면 빈 목록 반환
        return render_template('index.html', texts=[], sources=[])
    
    # 현재 로그인한 사용자 ID
    current_user_id = session.get('db_user_id', session.get('user_name', 'Unknown'))
    
    # IN 절을 위한 파라미터 생성
    source_params = {f'src{i}': src for i, src in enumerate(user_sources)}
    source_placeholders = ', '.join([f':src{i}' for i in range(len(user_sources))])
    source_params['current_user_id'] = current_user_id

    query = text(f"""
        SELECT
    t.id,
    t.title,
    t.source,
    t.content,
    ISNULL(w.word_count, 0) AS word_count,
    ISNULL(l.learned_count, 0) AS learned_count,
    ISNULL(tc.test_count, 0) AS test_count
FROM text_records_rows t

LEFT JOIN (
    SELECT text_id, COUNT(*) AS word_count
    FROM words_rows
    GROUP BY text_id
) w ON t.id = w.text_id

LEFT JOIN (
    SELECT text_id, COUNT(*) AS learned_count
    FROM words_rows
    WHERE ISNULL(is_learned, 0) = 1
    GROUP BY text_id
) l ON t.id = l.text_id

LEFT JOIN (
    SELECT
        CASE
            WHEN CHARINDEX(' ', test_name + ' ') > 1 THEN LEFT(test_name, CHARINDEX(' ', test_name + ' ') - 1)
            WHEN PATINDEX('%[^0-9]%', test_name) > 1 THEN LEFT(test_name, PATINDEX('%[^0-9]%', test_name) - 1)
            ELSE test_name
        END AS text_id,
        COUNT(*) AS test_count
    FROM test_records_rows
    WHERE user_id = :current_user_id
    GROUP BY
        CASE
            WHEN CHARINDEX(' ', test_name + ' ') > 1 THEN LEFT(test_name, CHARINDEX(' ', test_name + ' ') - 1)
            WHEN PATINDEX('%[^0-9]%', test_name) > 1 THEN LEFT(test_name, PATINDEX('%[^0-9]%', test_name) - 1)
            ELSE test_name
        END
) tc ON t.id = tc.text_id

WHERE t.source IN ({source_placeholders})

ORDER BY t.id ASC;
    """)
    texts = db.session.execute(query, source_params).fetchall()

    id_to_source = {}
    title_to_sources = {}
    title_to_latest_source = {}
    title_to_latest_numeric_id = {}
    for row in texts:
        row_id = str(getattr(row, 'id', '') or '').strip()
        row_title = str(getattr(row, 'title', '') or '').strip()
        row_title_key = normalize_test_title(row_title)
        row_source = str(getattr(row, 'source', '') or '').strip()
        if row_id and row_source:
            id_to_source[row_id] = row_source
        if row_title_key and row_source:
            if row_title_key not in title_to_sources:
                title_to_sources[row_title_key] = set()
            title_to_sources[row_title_key].add(row_source)
            try:
                row_numeric_id = int(row_id)
            except Exception:
                row_numeric_id = -1
            prev_numeric_id = title_to_latest_numeric_id.get(row_title_key, -1)
            if row_numeric_id >= prev_numeric_id:
                title_to_latest_numeric_id[row_title_key] = row_numeric_id
                title_to_latest_source[row_title_key] = row_source

    initial_source = ""
    recent_test_rows = db.session.execute(text("""
        SELECT TOP 200 test_name
        FROM test_records_rows
        WHERE user_id = :user_id
        ORDER BY completed_at DESC, created_at DESC
    """), {"user_id": current_user_id}).fetchall()
    for test_row in recent_test_rows:
        test_name = str(getattr(test_row, 'test_name', '') or '').strip()
        if not test_name:
            continue
        id_match = re.match(r'^(\d+)', test_name)
        if id_match:
            matched_source = id_to_source.get(id_match.group(1))
            if matched_source:
                initial_source = matched_source
                break
        test_name_key = normalize_test_title(test_name)
        matched_sources = title_to_sources.get(test_name_key)
        if matched_sources and len(matched_sources) == 1:
            initial_source = next(iter(matched_sources))
            break
        if matched_sources and len(matched_sources) > 1:
            latest_source = title_to_latest_source.get(test_name_key, '')
            if latest_source:
                initial_source = latest_source
                break

    return render_template('index.html',
                           texts=texts,
                           sources=user_sources,
                           initial_source=initial_source)


@app.route('/text_records')
@login_required
def text_records():
    # 사용자가 등록한 출처 목록
    user_sources = get_user_sources()
    
    if not user_sources:
        return render_template('text_records.html', records=[], sources=[])
    
    # IN 절을 위한 파라미터 생성
    source_params = {f'src{i}': src for i, src in enumerate(user_sources)}
    source_placeholders = ', '.join([f':src{i}' for i in range(len(user_sources))])
    
    # 사용자 출처에 해당하는 텍스트만 조회
    query = text(f"SELECT * FROM text_records_rows WHERE source IN ({source_placeholders}) ORDER BY id")
    records = db.session.execute(query, source_params).fetchall()

    return render_template('text_records.html', 
                           records=records, 
                           sources=user_sources)


@app.route('/toefl_word_register')
@login_required
def toefl_word_register():
    """엑셀 붙여넣기 기반 TOEFL 단어 일괄 등록 페이지"""
    return render_template('toefl_word_register.html')


@app.route('/api/toefl_words/bulk_insert', methods=['POST'])
@login_required
def bulk_insert_tofel_words():
    """vacab_tofle 테이블에 단어 일괄 등록"""
    payload = request.get_json(silent=True) or {}
    rows = payload.get('rows', [])
    default_day_group = str(payload.get('default_day_group', '')).strip()

    if not isinstance(rows, list) or len(rows) == 0:
        return jsonify({'ok': False, 'error': '등록할 데이터가 없습니다.'}), 400

    cleaned_rows = []
    for idx, row in enumerate(rows, start=1):
        if not isinstance(row, dict):
            return jsonify({'ok': False, 'error': f'{idx}번째 행 형식이 올바르지 않습니다.'}), 400

        day_group = str(row.get('day_group', '')).strip() or default_day_group
        word = str(row.get('word', '')).strip()
        pos = str(row.get('pos', '')).strip()
        meaning_en = str(row.get('meaning_en', '')).strip()
        meaning_ko = str(row.get('meaning_ko', '')).strip()
        example_sentence = str(row.get('example_sentence', '')).strip()
        is_known_raw = str(row.get('is_known', '0')).strip()

        if not day_group or not word:
            return jsonify({'ok': False, 'error': f'{idx}번째 행의 필수값(day_group, word)이 비어 있습니다.'}), 400

        try:
            is_known = int(float(is_known_raw)) if is_known_raw else 0
        except ValueError:
            is_known = 0

        cleaned_rows.append({
            'day_group': day_group,
            'word': word,
            'pos': pos,
            'meaning_en': meaning_en,
            'meaning_ko': meaning_ko,
            'example_sentence': example_sentence,
            'is_known': 1 if is_known else 0,
        })

    try:
        group_max_no = {}
        for group in {r['day_group'] for r in cleaned_rows}:
            max_no_sql = text("""
                SELECT ISNULL(MAX(TRY_CAST(no AS INT)), 0) AS max_no
                FROM vacab_tofle
                WHERE day_group = :day_group
            """)
            max_no_row = db.session.execute(max_no_sql, {'day_group': group}).fetchone()
            group_max_no[group] = int(max_no_row.max_no or 0)

        rows_to_insert = []
        for r in cleaned_rows:
            group = r['day_group']
            group_max_no[group] += 1
            rows_to_insert.append({
                'day_group': group,
                'no': group_max_no[group],
                'word': r['word'],
                'pos': r['pos'],
                'meaning_en': r['meaning_en'],
                'meaning_ko': r['meaning_ko'],
                'example_sentence': r['example_sentence'],
                'is_known': r['is_known'],
            })

        insert_sql = text("""
            INSERT INTO vacab_tofle
                (day_group, no, word, pos, meaning_en, meaning_ko, example_sentence, created_at, is_known)
            VALUES
                (:day_group, :no, :word, :pos, :meaning_en, :meaning_ko, :example_sentence,
                 DATEADD(hour, 9, SYSUTCDATETIME()), :is_known)
        """)
        db.session.execute(insert_sql, rows_to_insert)
        db.session.commit()
        return jsonify({'ok': True, 'inserted': len(rows_to_insert)})
    except Exception as e:
        db.session.rollback()
        return jsonify({'ok': False, 'error': str(e)}), 500


@app.route('/api/toefl_words/recent')
@login_required
def recent_tofel_words():
    """최근 등록된 TOEFL 단어 조회(등록 검증용)"""
    day_group = str(request.args.get('day_group', '')).strip()
    limit_raw = str(request.args.get('limit', '30')).strip()

    try:
        limit = int(limit_raw)
    except ValueError:
        limit = 30

    if limit < 1:
        limit = 1
    if limit > 100:
        limit = 100

    try:
        if day_group:
            query = text(f"""
                SELECT TOP {limit}
                    id, day_group, no, word, pos, meaning_en, meaning_ko, example_sentence, created_at, is_known
                FROM vacab_tofle
                WHERE day_group = :day_group
                ORDER BY created_at DESC, id DESC
            """)
            rows = db.session.execute(query, {'day_group': day_group}).fetchall()
        else:
            query = text(f"""
                SELECT TOP {limit}
                    id, day_group, no, word, pos, meaning_en, meaning_ko, example_sentence, created_at, is_known
                FROM vacab_tofle
                ORDER BY created_at DESC, id DESC
            """)
            rows = db.session.execute(query).fetchall()

        items = [
            {
                'id': r.id,
                'day_group': r.day_group,
                'no': r.no,
                'word': r.word,
                'pos': r.pos,
                'meaning_en': r.meaning_en,
                'meaning_ko': r.meaning_ko,
                'example_sentence': r.example_sentence,
                'created_at': str(r.created_at),
                'is_known': r.is_known,
            }
            for r in rows
        ]
        return jsonify({'ok': True, 'items': items})
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e)}), 500







# ✅ 단어 테스트 페이지
@app.route('/test/<text_id>')
def word_test(text_id):
    # 암기되지 않은 단어만 가져오기 (is_learned가 False 또는 NULL)
    words = WordsRow.query.filter_by(text_id=text_id).filter(
        or_(WordsRow.is_learned == False, WordsRow.is_learned.is_(None))
    ).all()
    
    # language와 pronunciation 정보 포함
    word_list = []
    for w in words:
        word_data = {
            "word": w.word,
            "meaning": w.meaning,
            "text_title": w.text_title
        }
        # 한자인 경우에만 pronunciation 추가
        if hasattr(w, 'language') and w.language == 'chinese':
            word_data["pronunciation"] = getattr(w, 'pronunciation', '')
            word_data["language"] = 'chinese'
        else:
            word_data["language"] = 'english'
            
        word_list.append(word_data)
    
    return render_template('test_modal.html', words=word_list, text_id=text_id)


# ✅ 테스트 결과 저장
@app.route('/save_test_result', methods=['POST'])
@login_required
def save_test_result():
    data = request.get_json()
    record_id = str(uuid.uuid4())
    test_name = str(data.get('test_name', '') or '').strip()
    text_id = str(data.get('text_id', '') or '').strip()
    if text_id:
        normalized_prefix = f"{text_id} "
        if not test_name.startswith(normalized_prefix):
            test_name = f"{text_id} {test_name}" if test_name else text_id
    score = int(round(data.get('score', 0)))
    total = data.get('total_questions', 0)
    correct = data.get('correct_answers', 0)
    duration = data.get('duration', 0)
    wrong_words = json.dumps(data.get('wrong_words', []), ensure_ascii=False)
    user_id = session.get('db_user_id', session.get('user_name', 'Unknown'))

    try:
        insert_query = text("""
            INSERT INTO test_records_rows 
                (id, test_name, total_questions, correct_answers, score, duration, test_words, completed_at, created_at, user_id)
            VALUES 
                (:id, :test_name, :total_questions, :correct_answers, :score, :duration, :test_words, 
                 DATEADD(hour, 9, SYSUTCDATETIME()), DATEADD(hour, 9, SYSUTCDATETIME()), :user_id)
        """)
        db.session.execute(insert_query, {
            "id": record_id,
            "test_name": test_name,
            "total_questions": total,
            "correct_answers": correct,
            "score": score,
            "duration": duration,
            "test_words": wrong_words,
            "user_id": user_id
        })
        db.session.commit()
        return jsonify({"message": "저장 완료", "score": score})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


# ✅ 암기카드 페이지
@app.route('/flashcards/<text_id>')
def flashcards(text_id):
    ensure_text_language_column()
    # 암기되지 않은 단어만 가져오기 (is_learned가 False 또는 NULL)
    text_id_literal = _sql_literal(text_id)
    text_row = db.session.execute(text(f"""
        SELECT title, language
        FROM text_records_rows
        WHERE id = {text_id_literal}
    """)).fetchone()
    text_language = normalize_language_value(getattr(text_row, 'language', None) or 'english')

    words = db.session.execute(text(f"""
        SELECT word, meaning, text_title, sentence, language
        FROM words_rows
        WHERE text_id = {text_id_literal}
          AND (is_learned = 0 OR is_learned IS NULL)
    """)).fetchall()
    word_list = [
        {
            "word": w.word,
            "meaning": w.meaning,
            "text_title": w.text_title,
            "sentence": (w.sentence or ""),
            "language": normalize_language_value(w.language or text_language),
        }
        for w in words
    ]
    return render_template('flashcard_modal.html', words=word_list, text_id=text_id)


# ✅ API: refresh counts for a text (word_count, test_count)
@app.route('/_refresh_text_counts/<text_id>')
@login_required
def refresh_text_counts(text_id):
    wc_row = db.session.execute(text("SELECT COUNT(*) AS cnt FROM words_rows WHERE text_id = :text_id"), {"text_id": text_id}).fetchone()
    word_count = wc_row.cnt if hasattr(wc_row, 'cnt') else (wc_row[0] if wc_row else 0)

    # 현재 로그인한 사용자의 테스트 기록만 카운트
    current_user_id = session.get('db_user_id', session.get('user_name', 'Unknown'))
    tc_row = db.session.execute(
        text("""
            SELECT COUNT(*) AS cnt
            FROM test_records_rows
            WHERE (
                CASE
                    WHEN CHARINDEX(' ', test_name + ' ') > 1 THEN LEFT(test_name, CHARINDEX(' ', test_name + ' ') - 1)
                    WHEN PATINDEX('%[^0-9]%', test_name) > 1 THEN LEFT(test_name, PATINDEX('%[^0-9]%', test_name) - 1)
                    ELSE test_name
                END
            ) = :text_id
            AND user_id = :user_id
        """),
        {"text_id": text_id, "user_id": current_user_id}
    ).fetchone()
    test_count = tc_row.cnt if hasattr(tc_row, 'cnt') else (tc_row[0] if tc_row else 0)

    return jsonify({"word_count": int(word_count), "test_count": int(test_count)})


# ✅ 학습 로그 페이지
# ✅ 단어 관리 전체 화면 페이지
@app.route('/word_management')
@login_required
def word_management():
    user_sources = get_user_sources()
    return render_template('word_management.html', sources=user_sources)

@app.route('/learning_log')
@login_required
def learning_log():
    q = request.args.get('q', '').strip()
    selected_user = request.args.get('user_name', '').strip()
    view_all = request.args.get('view_all', '1') == '1'
    user_id = session.get('db_user_id')
    is_admin = session.get('is_admin', False)
    
    # 디버깅: user_id가 None인 경우 체크
    if user_id is None:
        print(f"WARNING: db_user_id is None in session. Session data: {dict(session)}")
        user_id = session.get('user_name', 'Unknown')  # 기본값
    
    # user_id를 user_name으로 매핑 (user_id가 이미 이름이므로 그대로 사용)
    user_map = {u['user_id']: u['name'] for u in USERS}
    
    # 전체 보기 선택 여부 (모든 사용자 가능)
    show_all = view_all
    
    print(f"DEBUG: user_id={user_id}, is_admin={is_admin}, view_all={view_all}, show_all={show_all}")

    if q:
        if show_all:
            logs_query = text("""
                SELECT id, test_name, total_questions, correct_answers, score, duration, completed_at, test_words, user_id
                FROM test_records_rows
                WHERE test_name LIKE :q
                ORDER BY completed_at DESC
            """)
            logs = db.session.execute(logs_query, {"q": f"%{q}%"}).fetchall()

            summary_query = text("""
                SELECT 
                    user_id, 
                    COUNT(*) AS test_count
                FROM test_records_rows
                WHERE test_name LIKE :q
                GROUP BY user_id
                ORDER BY test_count DESC
            """)
            summary_rows = db.session.execute(summary_query, {"q": f"%{q}%"}).fetchall()
        else:
            logs_query = text("""
                SELECT id, test_name, total_questions, correct_answers, score, duration, completed_at, test_words, user_id
                FROM test_records_rows
                WHERE test_name LIKE :q AND user_id = :user_id
                ORDER BY completed_at DESC
            """)
            logs = db.session.execute(logs_query, {"q": f"%{q}%", "user_id": user_id}).fetchall()

            summary_query = text("""
                SELECT 
                    user_id, 
                    COUNT(*) AS test_count
                FROM test_records_rows
                WHERE test_name LIKE :q AND user_id = :user_id
                GROUP BY user_id
                ORDER BY test_count DESC
            """)
            summary_rows = db.session.execute(summary_query, {"q": f"%{q}%", "user_id": user_id}).fetchall()
    else:
        if show_all:
            logs_query = text("""
                SELECT id, test_name, total_questions, correct_answers, score, duration, completed_at, test_words, user_id
                FROM test_records_rows
                ORDER BY completed_at DESC
            """)
            logs = db.session.execute(logs_query).fetchall()

            summary_query = text("""
                SELECT 
                    user_id, 
                    COUNT(*) AS test_count
                FROM test_records_rows
                GROUP BY user_id
                ORDER BY test_count DESC
            """)
            summary_rows = db.session.execute(summary_query).fetchall()
        else:
            logs_query = text("""
                SELECT id, test_name, total_questions, correct_answers, score, duration, completed_at, test_words, user_id
                FROM test_records_rows
                WHERE user_id = :user_id
                ORDER BY completed_at DESC
            """)
            logs = db.session.execute(logs_query, {"user_id": user_id}).fetchall()

            summary_query = text("""
                SELECT 
                    user_id, 
                    COUNT(*) AS test_count
                FROM test_records_rows
                WHERE user_id = :user_id
                GROUP BY user_id
                ORDER BY test_count DESC
            """)
            summary_rows = db.session.execute(summary_query, {"user_id": user_id}).fetchall()

    summary = [{"test_name": user_map.get(r.user_id, str(r.user_id or 'Unknown')), "test_count": r.test_count} for r in summary_rows]

    # distinct test names for datalist/autocomplete
    if show_all:
        tn_rows = db.session.execute(text("SELECT DISTINCT test_name FROM test_records_rows ORDER BY test_name")).fetchall()
        un_rows = db.session.execute(text("SELECT DISTINCT user_id FROM test_records_rows WHERE user_id IS NOT NULL ORDER BY user_id")).fetchall()
    else:
        tn_rows = db.session.execute(text("SELECT DISTINCT test_name FROM test_records_rows WHERE user_id = :user_id ORDER BY test_name"), {"user_id": user_id}).fetchall()
        un_rows = db.session.execute(text("SELECT DISTINCT user_id FROM test_records_rows WHERE user_id = :user_id ORDER BY user_id"), {"user_id": user_id}).fetchall()
    test_names = [r.test_name for r in tn_rows]

    user_options = []
    for row in un_rows:
        display_name = user_map.get(row.user_id, str(row.user_id or 'Unknown'))
        if display_name not in user_options:
            user_options.append(display_name)

    formatted_logs = []
    for row in logs:
        try:
            wrong_list = json.loads(row.test_words) if row.test_words else []
        except:
            wrong_list = []
        formatted_logs.append({
            "id": row.id,
            "test_name": row.test_name,
            "total_questions": row.total_questions,
            "correct_answers": row.correct_answers,
            "score": float(row.score),
            "duration": row.duration,
            "completed_at": row.completed_at,
            "test_words": wrong_list,
            "user_name": user_map.get(row.user_id, str(row.user_id or 'Unknown'))
        })

    if selected_user:
        formatted_logs = [log for log in formatted_logs if log.get("user_name") == selected_user]

    # 기존 test_words(JSON) 데이터를 재활용한 사용자별 누적 오답 통계
    wrong_word_stats = {}
    for log in formatted_logs:
        completed_at = log.get("completed_at")
        wrong_items = log.get("test_words") or []

        for item in wrong_items:
            if isinstance(item, dict):
                raw_word = (item.get("word") or item.get("correct") or "").strip()
                meaning = (item.get("meaning") or "").strip()
                user_input = (item.get("user") or "").strip()
            else:
                raw_word = str(item or "").strip()
                meaning = ""
                user_input = ""

            if not raw_word:
                continue

            key = raw_word.lower()
            if key not in wrong_word_stats:
                wrong_word_stats[key] = {
                    "word": raw_word,
                    "meaning": meaning,
                    "wrong_count": 0,
                    "last_wrong_at": None,
                    "last_input": "",
                }

            stat = wrong_word_stats[key]
            stat["wrong_count"] += 1

            if meaning and not stat.get("meaning"):
                stat["meaning"] = meaning

            if completed_at and (stat["last_wrong_at"] is None or completed_at > stat["last_wrong_at"]):
                stat["last_wrong_at"] = completed_at
                stat["last_input"] = user_input
                stat["word"] = raw_word

    wrong_word_top = []
    for stat in wrong_word_stats.values():
        wrong_word_top.append({
            "word": stat.get("word") or "",
            "meaning": stat.get("meaning") or "",
            "wrong_count": int(stat.get("wrong_count") or 0),
            "last_input": stat.get("last_input") or "",
            "last_wrong_at": stat["last_wrong_at"].strftime("%Y-%m-%d %H:%M") if stat.get("last_wrong_at") else "",
        })

    wrong_word_top.sort(key=lambda x: (x.get("wrong_count", 0), x.get("last_wrong_at", "")), reverse=True)

    # 테스트 제목별 누적 오답 통계 (지난 시험 제외/선택 복습용)
    wrong_word_stats_by_title = {}
    wrong_word_title_options = []

    for log in formatted_logs:
        title = (log.get("test_name") or "Unknown").strip() or "Unknown"
        if title not in wrong_word_stats_by_title:
            wrong_word_stats_by_title[title] = {}
            wrong_word_title_options.append(title)

        completed_at = log.get("completed_at")
        wrong_items = log.get("test_words") or []

        for item in wrong_items:
            if isinstance(item, dict):
                raw_word = (item.get("word") or item.get("correct") or "").strip()
                meaning = (item.get("meaning") or "").strip()
                user_input = (item.get("user") or "").strip()
            else:
                raw_word = str(item or "").strip()
                meaning = ""
                user_input = ""

            if not raw_word:
                continue

            title_stats = wrong_word_stats_by_title[title]
            key = raw_word.lower()
            if key not in title_stats:
                title_stats[key] = {
                    "word": raw_word,
                    "meaning": meaning,
                    "wrong_count": 0,
                    "last_wrong_at": None,
                    "last_input": "",
                }

            stat = title_stats[key]
            stat["wrong_count"] += 1

            if meaning and not stat.get("meaning"):
                stat["meaning"] = meaning

            if completed_at and (stat["last_wrong_at"] is None or completed_at > stat["last_wrong_at"]):
                stat["last_wrong_at"] = completed_at
                stat["last_input"] = user_input
                stat["word"] = raw_word

    wrong_word_top_by_title = {}
    for title, stats_map in wrong_word_stats_by_title.items():
        items = []
        for stat in stats_map.values():
            items.append({
                "word": stat.get("word") or "",
                "meaning": stat.get("meaning") or "",
                "wrong_count": int(stat.get("wrong_count") or 0),
                "last_input": stat.get("last_input") or "",
                "last_wrong_at": stat["last_wrong_at"].strftime("%Y-%m-%d %H:%M") if stat.get("last_wrong_at") else "",
            })

        items.sort(key=lambda x: (x.get("wrong_count", 0), x.get("last_wrong_at", "")), reverse=True)
        wrong_word_top_by_title[title] = items

    today_kst = datetime.now(KST).date()
    heatmap_start = today_kst - timedelta(days=364)
    user_daily_map = {}

    for log in formatted_logs:
        completed_at = log.get("completed_at")
        if not completed_at:
            continue

        completed_date = completed_at.date() if hasattr(completed_at, "date") else None
        if not completed_date or completed_date < heatmap_start or completed_date > today_kst:
            continue

        user_name = log.get("user_name") or "Unknown"
        date_key = completed_date.strftime("%Y-%m-%d")

        if user_name not in user_daily_map:
            user_daily_map[user_name] = {}
        if date_key not in user_daily_map[user_name]:
            user_daily_map[user_name][date_key] = {"count": 0, "score_sum": 0.0}

        user_daily_map[user_name][date_key]["count"] += 1
        user_daily_map[user_name][date_key]["score_sum"] += float(log.get("score") or 0)

    heatmap_users = []
    for name, date_map in user_daily_map.items():
        normalized_dates = {}
        total_tests = 0
        for date_key, item in date_map.items():
            count = int(item.get("count", 0))
            if count <= 0:
                continue
            avg_score = round(float(item.get("score_sum", 0.0)) / count, 1)
            normalized_dates[date_key] = {"count": count, "avg_score": avg_score}
            total_tests += count

        heatmap_users.append({
            "user_name": name,
            "total_tests": total_tests,
            "active_days": len(normalized_dates),
            "dates": normalized_dates,
        })

    heatmap_users.sort(key=lambda x: x.get("total_tests", 0), reverse=True)

    return render_template(
        'learning_log.html',
        logs=formatted_logs,
        wrong_word_top=wrong_word_top,
        wrong_word_top_by_title=wrong_word_top_by_title,
        wrong_word_title_options=wrong_word_title_options,
        summary=summary,
        q=q,
        test_names=test_names,
        is_admin=is_admin,
        view_all=view_all,
        user_options=user_options,
        selected_user=selected_user,
        heatmap_users=heatmap_users,
        heatmap_start=heatmap_start.strftime("%Y-%m-%d"),
        heatmap_end=today_kst.strftime("%Y-%m-%d"),
    )


@app.route('/math_quiz')
@login_required
def math_quiz():
    user_id = session.get('db_user_id', session.get('user_name', 'Unknown'))
    math_test_name = '수학 꼭짓점 변환 테스트'

    count_row = db.session.execute(
        text("""
            SELECT COUNT(*) AS cnt
            FROM test_records_rows
            WHERE test_name = :test_name
              AND user_id = :user_id
        """),
        {"test_name": math_test_name, "user_id": user_id}
    ).fetchone()
    attempt_count = int(count_row.cnt if hasattr(count_row, 'cnt') else (count_row[0] if count_row else 0))

    rows = db.session.execute(
        text("""
            SELECT TOP 30 id, total_questions, correct_answers, score, duration, completed_at, test_words
            FROM test_records_rows
            WHERE test_name = :test_name
              AND user_id = :user_id
            ORDER BY completed_at DESC
        """),
        {"test_name": math_test_name, "user_id": user_id}
    ).fetchall()

    history = []
    total_wrong_count = 0

    for row in rows:
        try:
            wrong_items = json.loads(row.test_words) if row.test_words else []
        except Exception:
            wrong_items = []

        wrong_count = len(wrong_items)
        total_wrong_count += wrong_count

        history.append({
            "id": row.id,
            "completed_at": row.completed_at.strftime('%Y-%m-%d %H:%M') if row.completed_at else '-',
            "total_questions": int(row.total_questions or 0),
            "correct_answers": int(row.correct_answers or 0),
            "score": int(round(float(row.score or 0))),
            "duration": int(row.duration or 0),
            "wrong_count": wrong_count,
            "wrong_items": wrong_items,
        })

    latest_score = history[0]["score"] if history else None

    return render_template(
        'math_quiz.html',
        attempt_count=attempt_count,
        total_wrong_count=total_wrong_count,
        latest_score=latest_score,
        history=history,
        test_name=math_test_name,
    )


@app.route('/japanese/register')
@login_required
def japanese_register():
    ensure_japanese_study_table()

    success = (request.args.get('success') or '').strip()
    error = (request.args.get('error') or '').strip()
    draft_title = (request.args.get('title') or '').strip()
    draft_text = ''

    rows = db.session.execute(text("""
        SELECT TOP 100
            day_no,
            day_code,
            study_title,
            category,
            japanese_text,
            hiragana,
            korean_meaning,
            natural_translation,
            key_words,
            grammar_point,
            created_at,
            updated_at
        FROM japanese_daily_study_rows
        ORDER BY day_no ASC
    """)).fetchall()

    default_title = _get_next_study_title()

    return render_template(
        'japanese_register.html',
        rows=rows,
        success=success,
        error=error,
        draft_title=draft_title,
        draft_text=draft_text,
        parsed_rows=[],
        default_title=default_title,
    )


def _day_code(day_no: int) -> str:
    return f"DAY {int(day_no):02d}"


def _get_next_study_title() -> str:
    titles = db.session.execute(text("""
        SELECT DISTINCT study_title
        FROM japanese_daily_study_rows
        WHERE study_title IS NOT NULL AND LTRIM(RTRIM(study_title)) <> ''
    """)).fetchall()

    max_no = 0
    for row in titles:
        title = str(getattr(row, 'study_title', '') or '').strip()
        match = re.search(r"(?i)^\s*day\s*(\d+)\s*$", title)
        if not match:
            continue
        try:
            value = int(match.group(1))
        except Exception:
            continue
        if value > max_no:
            max_no = value

    if max_no <= 0:
        return "DAY 01"
    return f"DAY {max_no + 1}"


def ensure_japanese_study_table():
    db.session.execute(text("""
        IF OBJECT_ID('dbo.japanese_daily_study_rows', 'U') IS NULL
        BEGIN
            CREATE TABLE dbo.japanese_daily_study_rows (
                id INT IDENTITY(1,1) PRIMARY KEY,
                day_no INT NOT NULL,
                day_code NVARCHAR(20) NOT NULL,
                study_title NVARCHAR(200) NULL,
                category NVARCHAR(50) NOT NULL,
                japanese_text NVARCHAR(MAX) NOT NULL,
                hiragana NVARCHAR(MAX) NULL,
                korean_meaning NVARCHAR(MAX) NULL,
                natural_translation NVARCHAR(MAX) NULL,
                key_words NVARCHAR(500) NULL,
                grammar_point NVARCHAR(500) NULL,
                created_by NVARCHAR(100) NULL,
                updated_by NVARCHAR(100) NULL,
                created_at DATETIME2 NOT NULL DEFAULT DATEADD(hour, 9, SYSUTCDATETIME()),
                updated_at DATETIME2 NULL
            );
        END

        IF COL_LENGTH('dbo.japanese_daily_study_rows', 'study_title') IS NULL
        BEGIN
            ALTER TABLE dbo.japanese_daily_study_rows
            ADD study_title NVARCHAR(200) NULL;
        END

        IF EXISTS (
            SELECT 1
            FROM sys.indexes
            WHERE name = 'UX_japanese_daily_study_rows_day_no'
              AND object_id = OBJECT_ID('dbo.japanese_daily_study_rows')
        )
        BEGIN
            DROP INDEX UX_japanese_daily_study_rows_day_no ON dbo.japanese_daily_study_rows;
        END

        IF NOT EXISTS (
            SELECT 1
            FROM sys.indexes
            WHERE name = 'UX_japanese_daily_study_rows_title_day_no'
              AND object_id = OBJECT_ID('dbo.japanese_daily_study_rows')
        )
        BEGIN
            CREATE UNIQUE INDEX UX_japanese_daily_study_rows_title_day_no
            ON dbo.japanese_daily_study_rows(study_title, day_no)
            WHERE study_title IS NOT NULL;
        END
    """))
    db.session.commit()


def _parse_tabbed_rows(raw_text: str) -> list[dict[str, Any]]:
    parsed: list[dict[str, Any]] = []

    for line in raw_text.splitlines():
        line_text = str(line or "").replace("\u00a0", " ").replace("\u200b", "").strip()
        if not line_text:
            continue

        # Markdown table separator line (e.g. |---|---|) is ignored.
        if re.fullmatch(r"\|?\s*:?[-]{2,}:?\s*(\|\s*:?[-]{2,}:?\s*)+\|?", line_text):
            continue

        # 1) Real TSV tabs
        # 2) Escaped tabs copied as literal "\\t"
        # 3) Markdown table row with "|"
        if "\t" in line_text:
            parts = [part.strip() for part in re.split(r"\t+", line_text) if part.strip()]
        elif "\\t" in line_text:
            parts = [part.strip() for part in re.split(r"(?:\\t)+", line_text) if part.strip()]
        elif "|" in line_text:
            parts = [part.strip() for part in line_text.strip('|').split('|') if part.strip()]
        else:
            parts = []

        if len(parts) < 8:
            continue

        header_first = re.sub(r"\s+", "", parts[0]).lower()
        if header_first in {"no", "번호"}:
            continue

        day_match = re.match(r"^(\d{1,3})$", parts[0])
        if not day_match:
            continue

        day_no = int(day_match.group(1))
        parsed.append({
            "day_no": day_no,
            "day_code": _day_code(day_no),
            "category": parts[1],
            "japanese_text": parts[2],
            "hiragana": parts[3],
            "korean_meaning": parts[4],
            "natural_translation": parts[5],
            "key_words": parts[6],
            "grammar_point": parts[7],
        })

    return parsed


def _parse_dense_rows(raw_text: str) -> list[dict[str, Any]]:
    pattern = re.compile(
        r"(?P<day_no>\d{1,3})\s*(?P<category>일상|직장|비즈니스|제조업)\s*"
        r"(?P<japanese_text>.+?。)\s*"
        r"(?P<hiragana>[ぁ-んァ-ンー・\s]+。)\s*"
        r"(?P<korean_meaning>[^.]+\.)\s*"
        r"(?P<natural_translation>[^.]+\.)\s*"
        r"(?P<key_words>.+?)\s*"
        r"(?P<grammar_point>\*\*.+?)(?=(?:\d{1,3}\s*(?:일상|직장|비즈니스|제조업))|$)",
        flags=re.DOTALL,
    )

    parsed: list[dict[str, Any]] = []
    for m in pattern.finditer(raw_text):
        day_no = int(m.group('day_no'))
        parsed.append({
            "day_no": day_no,
            "day_code": _day_code(day_no),
            "category": (m.group('category') or '').strip(),
            "japanese_text": (m.group('japanese_text') or '').strip(),
            "hiragana": (m.group('hiragana') or '').strip(),
            "korean_meaning": (m.group('korean_meaning') or '').strip(),
            "natural_translation": (m.group('natural_translation') or '').strip(),
            "key_words": (m.group('key_words') or '').strip(),
            "grammar_point": (m.group('grammar_point') or '').strip(),
        })

    return parsed


def parse_japanese_study_rows(raw_text: str) -> list[dict[str, Any]]:
    text_blob = str(raw_text or '').strip()
    if not text_blob:
        return []

    text_blob = text_blob.replace('\r\n', '\n').replace('\r', '\n')

    tabbed = _parse_tabbed_rows(text_blob)
    parsed = tabbed if tabbed else _parse_dense_rows(text_blob)

    by_day: dict[int, dict[str, Any]] = {}
    for row in parsed:
        day_no = int(row['day_no'])
        by_day[day_no] = row

    return [by_day[day_no] for day_no in sorted(by_day.keys())]


@app.route('/japanese/register/parse', methods=['POST'])
@login_required
def japanese_register_parse():
    ensure_japanese_study_table()

    study_title = (request.form.get('study_title') or '').strip()
    bulk_text = (request.form.get('bulk_text') or '').strip()

    rows = db.session.execute(text("""
        SELECT TOP 100
            day_no,
            day_code,
            study_title,
            category,
            japanese_text,
            hiragana,
            korean_meaning,
            natural_translation,
            key_words,
            grammar_point,
            created_at,
            updated_at
        FROM japanese_daily_study_rows
        ORDER BY day_no ASC
    """)).fetchall()

    default_title = _get_next_study_title()

    if not study_title:
        return render_template(
            'japanese_register.html',
            rows=rows,
            success='',
            error='제목을 입력하세요.',
            draft_title=study_title,
            draft_text=bulk_text,
            parsed_rows=[],
            default_title=default_title,
        )

    if not bulk_text:
        return render_template(
            'japanese_register.html',
            rows=rows,
            success='',
            error='붙여넣을 내용을 입력하세요.',
            draft_title=study_title,
            draft_text=bulk_text,
            parsed_rows=[],
            default_title=default_title,
        )

    parsed_rows = parse_japanese_study_rows(bulk_text)
    if not parsed_rows:
        return render_template(
            'japanese_register.html',
            rows=rows,
            success='',
            error='형식을 해석하지 못했습니다. 표 형태(탭 구분)로 다시 붙여 넣어 주세요.',
            draft_title=study_title,
            draft_text=bulk_text,
            parsed_rows=[],
            default_title=default_title,
        )

    return render_template(
        'japanese_register.html',
        rows=rows,
        success=f'파싱 완료: {len(parsed_rows)}건 확인됨',
        error='',
        draft_title=study_title,
        draft_text=bulk_text,
        parsed_rows=parsed_rows,
        default_title=default_title,
    )


@app.route('/japanese/register/import', methods=['POST'])
@login_required
def japanese_register_import():
    ensure_japanese_study_table()

    study_title = (request.form.get('study_title') or '').strip()
    bulk_text = (request.form.get('bulk_text') or '').strip()
    parsed_json = (request.form.get('parsed_json') or '').strip()
    if not study_title:
        return redirect(url_for('japanese_register', error='제목을 입력하세요.'))

    rows: list[dict[str, Any]] = []
    if parsed_json:
        try:
            loaded = json.loads(parsed_json)
            if isinstance(loaded, list):
                rows = loaded
        except Exception:
            rows = []

    if not rows:
        if not bulk_text:
            return redirect(url_for('japanese_register', error='붙여넣을 내용을 입력하세요.'))
        rows = parse_japanese_study_rows(bulk_text)

    if not rows:
        return redirect(url_for('japanese_register', error='파싱된 데이터가 없습니다. 먼저 파싱하기를 눌러 확인해 주세요.'))

    user_name = session.get('db_user_id', session.get('user_name', 'Unknown'))

    try:
        for row in rows:
            db.session.execute(text("""
                IF EXISTS (
                    SELECT 1
                    FROM japanese_daily_study_rows
                    WHERE study_title = :study_title
                      AND day_no = :day_no
                )
                BEGIN
                    UPDATE japanese_daily_study_rows
                    SET
                        day_code = :day_code,
                        study_title = :study_title,
                        category = :category,
                        japanese_text = :japanese_text,
                        hiragana = :hiragana,
                        korean_meaning = :korean_meaning,
                        natural_translation = :natural_translation,
                        key_words = :key_words,
                        grammar_point = :grammar_point,
                        updated_by = :updated_by,
                        updated_at = DATEADD(hour, 9, SYSUTCDATETIME())
                                        WHERE study_title = :study_title
                                            AND day_no = :day_no
                END
                ELSE
                BEGIN
                    INSERT INTO japanese_daily_study_rows (
                        day_no,
                        day_code,
                        study_title,
                        category,
                        japanese_text,
                        hiragana,
                        korean_meaning,
                        natural_translation,
                        key_words,
                        grammar_point,
                        created_by
                    ) VALUES (
                        :day_no,
                        :day_code,
                        :study_title,
                        :category,
                        :japanese_text,
                        :hiragana,
                        :korean_meaning,
                        :natural_translation,
                        :key_words,
                        :grammar_point,
                        :created_by
                    )
                END
            """), {
                "day_no": row["day_no"],
                "day_code": row["day_code"],
                "study_title": study_title,
                "category": row["category"],
                "japanese_text": row["japanese_text"],
                "hiragana": row["hiragana"],
                "korean_meaning": row["korean_meaning"],
                "natural_translation": row["natural_translation"],
                "key_words": row["key_words"],
                "grammar_point": row["grammar_point"],
                "created_by": user_name,
                "updated_by": user_name,
            })

        db.session.commit()
    except Exception as exc:
        db.session.rollback()
        return redirect(url_for('japanese_register', error=f'저장 중 오류: {exc}'))

    return redirect(url_for('japanese_register', success=f'{len(rows)}건 저장 완료'))


@app.route('/japanese/daily-study')
@login_required
def japanese_daily_study():
    ensure_japanese_study_table()

    study_title = (request.args.get('study_title') or '').strip()
    category = (request.args.get('category') or '').strip()
    keyword = (request.args.get('q') or '').strip()

    where_parts = ["1=1"]
    params: dict[str, Any] = {}
    if study_title:
        where_parts.append("study_title = :study_title")
        params["study_title"] = study_title
    if category:
        where_parts.append("category = :category")
        params["category"] = category
    if keyword:
        where_parts.append("(" +
            "japanese_text LIKE :kw OR hiragana LIKE :kw OR korean_meaning LIKE :kw OR natural_translation LIKE :kw OR key_words LIKE :kw OR grammar_point LIKE :kw OR study_title LIKE :kw OR day_code LIKE :kw OR REPLACE(day_code, ' ', '') LIKE :kw_nospace OR CAST(day_no AS NVARCHAR(20)) LIKE :kw" +
        ")")
        params["kw"] = f"%{keyword}%"
        params["kw_nospace"] = f"%{keyword.replace(' ', '')}%"

    rows = db.session.execute(text(f"""
        SELECT
            day_no,
            day_code,
            study_title,
            category,
            japanese_text,
            hiragana,
            korean_meaning,
            natural_translation,
            key_words,
            grammar_point
        FROM japanese_daily_study_rows
        WHERE {' AND '.join(where_parts)}
        ORDER BY day_no ASC
    """), params).fetchall()

    title_options = db.session.execute(text("""
        SELECT DISTINCT study_title
        FROM japanese_daily_study_rows
        WHERE study_title IS NOT NULL AND LTRIM(RTRIM(study_title)) <> ''
        ORDER BY study_title ASC
    """)).fetchall()

    categories = db.session.execute(text("""
        SELECT DISTINCT category
        FROM japanese_daily_study_rows
        WHERE category IS NOT NULL AND LTRIM(RTRIM(category)) <> ''
        ORDER BY category ASC
    """)).fetchall()

    return render_template(
        'japanese_daily_study.html',
        rows=rows,
        title_options=[t.study_title for t in title_options if getattr(t, 'study_title', None)],
        selected_title=study_title,
        page_title_text=(rows[0].study_title if rows and getattr(rows[0], 'study_title', None) else study_title),
        categories=[c.category for c in categories if getattr(c, 'category', None)],
        selected_category=category,
        keyword=keyword,
    )


@app.route('/japanese/mobile')
@login_required
def japanese_mobile():
    ensure_japanese_study_table()
    # 챕터(study_title) 목록과 각 챕터의 문장 수를 반환
    chapters = db.session.execute(text("""
        SELECT study_title,
               COUNT(*) AS sentence_count
        FROM japanese_daily_study_rows
        WHERE study_title IS NOT NULL AND LTRIM(RTRIM(study_title)) <> ''
        GROUP BY study_title
        ORDER BY study_title ASC
    """)).fetchall()

    return render_template(
        'japanese_mobile.html',
        chapters=chapters,
    )


@app.route('/japanese/mobile/chapter/<path:study_title>')
@login_required
def japanese_mobile_chapter(study_title):
    ensure_japanese_study_table()

    rows = db.session.execute(text("""
        SELECT day_no, day_code, study_title, category,
               japanese_text, hiragana, korean_meaning,
               natural_translation, key_words, grammar_point
        FROM japanese_daily_study_rows
        WHERE study_title = :title
        ORDER BY day_no ASC
    """), {"title": study_title}).fetchall()

    # 이전/다음 챕터 (study_title 순서 기준)
    all_titles = db.session.execute(text("""
        SELECT study_title FROM japanese_daily_study_rows
        WHERE study_title IS NOT NULL AND LTRIM(RTRIM(study_title)) <> ''
        GROUP BY study_title
        ORDER BY study_title ASC
    """)).fetchall()
    title_list = [t.study_title for t in all_titles]
    idx = title_list.index(study_title) if study_title in title_list else -1
    prev_title = title_list[idx - 1] if idx > 0 else None
    next_title = title_list[idx + 1] if idx >= 0 and idx < len(title_list) - 1 else None

    sentences = [
        {
            "jp": r.japanese_text or "",
            "hira": r.hiragana or "",
            "meaning": r.korean_meaning or "",
        }
        for r in rows
    ]

    return render_template(
        'japanese_mobile_day.html',
        rows=rows,
        sentences=sentences,
        day_code=study_title,
        study_title=study_title,
        prev_title=prev_title,
        next_title=next_title,
    )


# ✅ 단어 찾기 페이지
@app.route('/word_search')
@login_required
def word_search():
    search_query = request.args.get('q', '').strip()
    search_type = request.args.get('type', 'word')  # word, meaning, all
    
    if not search_query:
        return render_template('word_search.html', words=[], search_query='', search_type=search_type)
    
    # 검색 조건 생성
    if search_type == 'word':
        sql_query = text("""
            SELECT id, word, meaning, exam_korean, sentence AS example, is_learned, 
                   text_id, text_title, created_at
            FROM words_rows
            WHERE word LIKE :query
            ORDER BY word ASC
        """)
        params = {"query": f"%{search_query}%"}
    elif search_type == 'meaning':
        sql_query = text("""
            SELECT id, word, meaning, exam_korean, sentence AS example, is_learned, 
                   text_id, text_title, created_at
            FROM words_rows
            WHERE meaning LIKE :query
            ORDER BY word ASC
        """)
        params = {"query": f"%{search_query}%"}
    else:  # all
        sql_query = text("""
            SELECT id, word, meaning, exam_korean, sentence AS example, is_learned, 
                   text_id, text_title, created_at
            FROM words_rows
            WHERE word LIKE :query OR meaning LIKE :query
            ORDER BY word ASC
        """)
        params = {"query": f"%{search_query}%"}
    
    results = db.session.execute(sql_query, params).fetchall()
    
    return render_template('word_search.html', 
                          words=results, 
                          search_query=search_query, 
                          search_type=search_type)


@app.route('/duplicate_words')
@login_required
def duplicate_words():
    """등록 단어 중 중복 단어를 source별 피벗 테이블로 표시"""
    user_sources = get_user_sources()
    if not user_sources:
        return render_template(
            'duplicate_words.html',
            sources=[],
            rows=[],
            duplicate_word_count=0,
            total_occurrences=0,
        )

    source_params = {f'src{i}': src for i, src in enumerate(user_sources)}
    source_placeholders = ', '.join([f':src{i}' for i in range(len(user_sources))])

    query = text(f"""
        SELECT
            LOWER(LTRIM(RTRIM(w.word))) AS word_key,
            MIN(LTRIM(RTRIM(w.word))) AS display_word,
            t.source AS source,
            COUNT(*) AS cnt
        FROM words_rows w
        JOIN text_records_rows t ON t.id = w.text_id
        WHERE w.word IS NOT NULL
          AND LTRIM(RTRIM(w.word)) <> ''
          AND t.source IN ({source_placeholders})
        GROUP BY LOWER(LTRIM(RTRIM(w.word))), t.source
    """)

    result = db.session.execute(query, source_params).fetchall()

    # word_key 기준으로 source별 출현 횟수 피벗
    word_map = {}
    for row in result:
        key = row.word_key
        if key not in word_map:
            word_map[key] = {
                'word': row.display_word,
                'by_source': {},
                'total': 0,
                'source_count': 0,
            }

        count_value = int(row.cnt or 0)
        word_map[key]['by_source'][row.source] = count_value
        word_map[key]['total'] += count_value

    for item in word_map.values():
        item['source_count'] = sum(1 for src in user_sources if item['by_source'].get(src, 0) > 0)

    # 중복 기준: 서로 다른 source 2개 이상
    rows = [
        {
            'word': item['word'],
            'total': item['total'],
            'source_count': item['source_count'],
            'by_source': item['by_source'],
        }
        for item in word_map.values()
        if item['source_count'] > 1
    ]

    rows.sort(key=lambda x: (-x['source_count'], -x['total'], x['word'].lower()))

    # source 정렬: 중복 단어가 많은 순 (내림차순)
    source_duplicate_counts = {src: 0 for src in user_sources}
    for row in rows:
        for src in user_sources:
            if row['by_source'].get(src, 0) > 0:
                source_duplicate_counts[src] += 1

    ordered_sources = sorted(
        user_sources,
        key=lambda src: (-source_duplicate_counts[src], src.lower())
    )

    # source 단위 상관성: 단어 존재 여부(0/1) 기반 Jaccard 유사도
    source_word_sets = {src: set() for src in user_sources}
    for item in word_map.values():
        for src in user_sources:
            if item['by_source'].get(src, 0) > 0:
                source_word_sets[src].add(item['word'])

    similarity_pairs = []
    for i, left_source in enumerate(ordered_sources):
        left_set = source_word_sets[left_source]
        for right_source in ordered_sources[i + 1:]:
            right_set = source_word_sets[right_source]
            inter_cnt = len(left_set & right_set)
            union_cnt = len(left_set | right_set)
            jaccard = (inter_cnt / union_cnt) if union_cnt else 0.0

            similarity_pairs.append({
                'left_source': left_source,
                'right_source': right_source,
                'intersection_count': inter_cnt,
                'union_count': union_cnt,
                'jaccard': jaccard,
            })

    similarity_pairs.sort(key=lambda x: (-x['jaccard'], -x['intersection_count'], x['left_source'], x['right_source']))
    top_similarity_pairs = similarity_pairs[:20]

    # 유사도 히트맵용 매트릭스 데이터
    pair_lookup = {}
    for pair in similarity_pairs:
        left_source = pair['left_source']
        right_source = pair['right_source']
        pair_lookup[(left_source, right_source)] = pair
        pair_lookup[(right_source, left_source)] = pair

    similarity_matrix = []
    for row_source in ordered_sources:
        cells = []
        for col_source in ordered_sources:
            if row_source == col_source:
                cells.append({
                    'jaccard': 1.0,
                    'intersection_count': len(source_word_sets[row_source]),
                    'is_diagonal': True,
                })
            else:
                pair = pair_lookup.get((row_source, col_source))
                if pair:
                    cells.append({
                        'jaccard': pair['jaccard'],
                        'intersection_count': pair['intersection_count'],
                        'is_diagonal': False,
                    })
                else:
                    cells.append({
                        'jaccard': 0.0,
                        'intersection_count': 0,
                        'is_diagonal': False,
                    })

        similarity_matrix.append({
            'source': row_source,
            'cells': cells,
        })

    # source 선택 시 보여줄 추천 목록 (유사도 상위 3개)
    source_recommendations = {}
    for src in ordered_sources:
        candidates = []
        for target in ordered_sources:
            if src == target:
                continue
            pair = pair_lookup.get((src, target))
            if not pair:
                continue

            candidates.append({
                'source': target,
                'jaccard': pair['jaccard'],
                'intersection_count': pair['intersection_count'],
            })

        candidates.sort(key=lambda x: (-x['jaccard'], -x['intersection_count'], x['source']))
        source_recommendations[src] = candidates[:3]

    source_stats = []
    duplicate_words = rows
    for src in ordered_sources:
        total_unique = len(source_word_sets[src])
        duplicate_unique = sum(1 for row in duplicate_words if row['by_source'].get(src, 0) > 0)
        duplicate_ratio = (duplicate_unique / total_unique) if total_unique else 0.0

        source_stats.append({
            'source': src,
            'total_unique_words': total_unique,
            'duplicate_words': duplicate_unique,
            'duplicate_ratio': duplicate_ratio,
        })

    return render_template(
        'duplicate_words.html',
        sources=ordered_sources,
        rows=rows,
        duplicate_word_count=len(rows),
        total_occurrences=sum(r['total'] for r in rows),
        top_similarity_pairs=top_similarity_pairs,
        similarity_matrix=similarity_matrix,
        source_recommendations=source_recommendations,
        source_stats=source_stats,
    )


# ✅ 단어 검색 API (구글이 사용중)
@app.route('/api/search_words')
@login_required
def api_search_words():
    """단어 검색 결과를 JSON으로 반환"""
    search_query = request.args.get('q', '').strip()
    search_type = request.args.get('type', 'word')  # word, meaning, all
    
    if not search_query:
        return jsonify([])
    
    pattern_literal = _sql_literal(f"%{search_query}%")

    # 검색 조건 생성
    if search_type == 'word':
        sql_query = text(f"""
            SELECT id, word, meaning, exam_korean, sentence AS example, is_learned, 
                   text_id, text_title, created_at
            FROM words_rows
            WHERE word LIKE {pattern_literal}
            ORDER BY word ASC
        """)
    elif search_type == 'meaning':
        sql_query = text(f"""
            SELECT id, word, meaning, exam_korean, sentence AS example, is_learned, 
                   text_id, text_title, created_at
            FROM words_rows
            WHERE meaning LIKE {pattern_literal}
            ORDER BY word ASC
        """)
    else:  # all
        sql_query = text(f"""
            SELECT id, word, meaning, exam_korean, sentence AS example, is_learned, 
                   text_id, text_title, created_at
            FROM words_rows
            WHERE word LIKE {pattern_literal} OR meaning LIKE {pattern_literal}
            ORDER BY word ASC
        """)
    
    results = db.session.execute(sql_query).fetchall()
    
    return jsonify([{
        "id": r.id,
        "word": r.word,
        "meaning": r.meaning,
        "example": r.example,
        "exam_korean": r.exam_korean,
        "is_learned": r.is_learned,
        "text_id": r.text_id,
        "text_title": r.text_title
    } for r in results])


def resolve_gtts_language(language_value):
    language = (language_value or 'english').strip().lower()
    if language in ('chinese', 'zh', 'zh-cn', '중국어'):
        return 'zh-cn', 'com.cn'
    if language in ('japanese', 'japaness', 'ja', 'jp', '일본어'):
        return 'ja', 'co.jp'
    return 'en', 'com'


@app.route('/tts/<word>')
def tts(word):
    # 기존 호환용 엔드포인트
    from sqlalchemy import or_
    w = db.session.query(WordsRow).filter(or_(WordsRow.word == word, WordsRow.word == word.strip())).first()
    lang, tld = resolve_gtts_language(w.language if w else 'english')
    tts = gTTS(word, lang=lang, tld=tld)
    mp3_fp = io.BytesIO()
    tts.write_to_fp(mp3_fp)
    mp3_fp.seek(0)
    return send_file(mp3_fp, mimetype='audio/mpeg')


@app.route('/tts_text')
def tts_text():
    text_value = (request.args.get('text') or '').strip()
    language_value = (request.args.get('lang') or 'english').strip()

    if not text_value:
        return jsonify({'error': 'text is required'}), 400

    lang, tld = resolve_gtts_language(language_value)
    tts = gTTS(text_value, lang=lang, tld=tld)
    mp3_fp = io.BytesIO()
    tts.write_to_fp(mp3_fp)
    mp3_fp.seek(0)
    return send_file(mp3_fp, mimetype='audio/mpeg')


@app.route('/tts_text_post', methods=['POST'])
def tts_text_post():
    payload = request.get_json(silent=True) or {}
    text_value = str(payload.get('text') or '').strip()
    language_value = str(payload.get('lang') or 'english').strip()

    if not text_value:
        return jsonify({'error': 'text is required'}), 400

    lang, tld = resolve_gtts_language(language_value)
    tts = gTTS(text_value, lang=lang, tld=tld)
    mp3_fp = io.BytesIO()
    tts.write_to_fp(mp3_fp)
    mp3_fp.seek(0)
    return send_file(mp3_fp, mimetype='audio/mpeg')


# ✅ 텍스트 수정 API
@app.route('/update_text', methods=['POST'])
def update_text():
    data = request.get_json()
    title = data.get('title')
    content = data.get('content')
    source = data.get('source')

    query = text("""
        UPDATE text_records_rows
        SET title = :title,
            content = :content,
            source = :source
        WHERE id = :id
    """)
    db.session.execute(query, {
        "id": data.get('id'),
        "title": title,
        "content": content,
        "source": source
    })
    db.session.commit()
    return jsonify({"message": "텍스트 수정 완료"})


# ✅ 단어 목록 가져오기
@app.route('/get_words/<text_id>')
def get_words(text_id):
    words = WordsRow.query.filter_by(text_id=text_id).all()
    return jsonify([{
        "id": w.id, 
        "word": w.word, 
        "meaning": w.meaning,
        "example": w.example or ""
    } for w in words])


# ✅ 단어 수정 API (일괄 수정 지원)
@app.route('/update_words', methods=['POST'])
def update_words():
    try:
        data = request.get_json()
        words = data.get('words', [])
        
        if not words:
            return jsonify({"error": "수정할 단어가 없습니다."}), 400
        
        for w in words:
            update_query = text("""
                UPDATE words_rows
                SET word = :word, 
                    meaning = :meaning,
                    sentence = :example,
                    exam_korean = :exam_korean,
                    is_learned = :is_learned,
                    updated_at = DATEADD(hour, 9, SYSUTCDATETIME())
                WHERE id = :id
            """)
            db.session.execute(update_query, {
                "id": w["id"], 
                "word": w["word"], 
                "meaning": w["meaning"],
                "example": w.get("example", ""),
                "exam_korean": w.get("exam_korean", ""),
                "is_learned": w.get("is_learned", 0)
            })
        
        db.session.commit()
        return jsonify({"message": f"{len(words)}개 단어 수정 완료"})
    
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


# ✅ 본문 언어 기준으로 단어 language 일괄 동기화
@app.route('/sync_word_languages', methods=['POST'])
def sync_word_languages():
    try:
        ensure_text_language_column()
        data = request.get_json() or {}
        text_id = (data.get('text_id') or '').strip()

        params = {}
        if text_id:
            text_rows = db.session.execute(
                text("SELECT id, language FROM text_records_rows WHERE id = :text_id"),
                {"text_id": text_id}
            ).fetchall()
        else:
            text_rows = db.session.execute(
                text("SELECT id, language FROM text_records_rows")
            ).fetchall()

        if not text_rows:
            return jsonify({"error": "대상 본문이 없습니다."}), 400

        updated = 0
        skipped = 0

        for row in text_rows:
            parent_text_id = row.id
            parent_language = normalize_language_value(getattr(row, 'language', None) or 'english')

            result = db.session.execute(text("""
                UPDATE words_rows
                SET language = :language,
                    updated_at = DATEADD(hour, 9, SYSUTCDATETIME())
                WHERE text_id = :text_id
            """), {
                "language": parent_language,
                "text_id": parent_text_id,
            })
            updated += result.rowcount or 0

        db.session.commit()
        return jsonify({
            "message": f"단어 language 동기화 완료 ({updated}건)" + (f" / 본문 {text_id}" if text_id else " / 전체 본문"),
            "updated": updated,
            "skipped": skipped,
        })

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


# ✅ 텍스트 업로드
@app.route('/upload_text', methods=['POST'])
def upload_text():
    try:
        ensure_text_language_column()
        data = request.get_json() or {}
        title = (data.get('title') or '').strip()
        source = (data.get('source') or '').strip()
        content = (data.get('content') or '').strip()
        language = normalize_language_value(data.get('language'))

        if not title or not content:
            return jsonify({"error": "제목과 본문 내용을 입력해주세요."}), 400

        requested_id = (data.get('id') or '').strip()
        base_id = requested_id or title.split(' ')[0][:8] or f"TXT{uuid.uuid4().hex[:5]}"
        record_id = base_id

        # ID 충돌 시 접미사를 붙여 유일한 ID 생성
        suffix = 1
        while db.session.execute(
            text("SELECT 1 FROM text_records_rows WHERE id = :id"),
            {"id": record_id}
        ).fetchone():
            suffix += 1
            record_id = f"{base_id}_{suffix}"

        query = text("""
            INSERT INTO text_records_rows (id, title, content, source, language, word_count, created_at, updated_at)
            VALUES (:id, :title, :content, :source, :language, 0, DATEADD(hour, 9, SYSUTCDATETIME()), DATEADD(hour, 9, SYSUTCDATETIME()))
        """)
        db.session.execute(query, {"id": record_id, "title": title, "content": content, "source": source, "language": language})
        db.session.commit()
        return jsonify({"message": f"텍스트 업로드 완료 ({record_id})"})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500


# ✅ 본문 대량 업로드
@app.route('/upload_texts_bulk', methods=['POST'])
def upload_texts_bulk():
    try:
        ensure_text_language_column()
        data = request.get_json() or {}
        texts = data.get('texts', [])
        bulk_language = normalize_language_value(data.get('language'))

        if not isinstance(texts, list) or not texts:
            return jsonify({"error": "본문 데이터가 없습니다."}), 400

        normalized = []
        for item in texts:
            if not isinstance(item, dict):
                continue
            row_id = (item.get('id') or '').strip()
            row_title = (item.get('title') or '').strip()
            row_source = (item.get('source') or '').strip()
            row_content = (item.get('content') or '').strip()
            row_language = normalize_language_value(item.get('language') or bulk_language)
            if not row_title or not row_content:
                continue
            normalized.append({
                "id": row_id,
                "title": row_title,
                "source": row_source,
                "content": row_content,
                "language": row_language,
            })

        if not normalized:
            return jsonify({"error": "유효한 본문 데이터가 없습니다."}), 400

        inserted = 0
        conflict_ids = []
        for row in normalized:
            base_id = row["id"] or row["title"].split(' ')[0][:8] or f"TXT{uuid.uuid4().hex[:5]}"
            record_id = base_id

            if row["id"]:
                exists = db.session.execute(
                    text("SELECT 1 FROM text_records_rows WHERE id = :id"),
                    {"id": record_id}
                ).fetchone()
                if exists:
                    conflict_ids.append(record_id)
                    continue
            else:
                suffix = 1
                while db.session.execute(
                    text("SELECT 1 FROM text_records_rows WHERE id = :id"),
                    {"id": record_id}
                ).fetchone():
                    suffix += 1
                    record_id = f"{base_id}_{suffix}"

            db.session.execute(text("""
                INSERT INTO text_records_rows (id, title, content, source, language, word_count, created_at, updated_at)
                VALUES (:id, :title, :content, :source, :language, 0, DATEADD(hour, 9, SYSUTCDATETIME()), DATEADD(hour, 9, SYSUTCDATETIME()))
            """), {
                "id": record_id,
                "title": row["title"],
                "content": row["content"],
                "source": row["source"],
                "language": row["language"],
            })
            inserted += 1

        db.session.commit()

        if conflict_ids:
            return jsonify({
                "message": f"본문 대량 업로드 완료 (저장 {inserted}건, 충돌 {len(conflict_ids)}건)",
                "conflict_ids": conflict_ids,
            })

        return jsonify({"message": f"본문 대량 업로드 완료 ({inserted}건)"})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500



# ✅ 단어 업로드 (날짜 필드 → 문자열 저장으로 수정)
@app.route('/upload_words', methods=['POST'])
def upload_words():
    try:
        ensure_text_language_column()
        data = request.get_json() or {}
        text_id = (data.get('text_id') or '').strip()
        raw_words = data.get('words', [])
        word_language_fallback = normalize_language_value(data.get('language'))

        # 프론트 입력 변형에 대비해 문자열 정규화
        words = []
        for w in raw_words:
            if not isinstance(w, dict):
                continue
            words.append({
                "text_id": str(w.get("text_id", "")).strip(),
                "word": str(w.get("word", "")).strip(),
                "meaning": str(w.get("meaning", "")).strip(),
                "example": str(w.get("example", "")).strip(),
                "exam_korean": str(w.get("exam_korean", "")).strip(),
                "is_learned": w.get("is_learned", 0),
            })

        if not words:
            return jsonify({"error": "단어 데이터가 없습니다."}), 400

        # 방어 로직: word 칼럼이 숫자(ID), meaning 칼럼이 영단어로 밀린 경우 자동 보정
        numeric_word_rows = [
            w for w in words
            if w.get("word", "").isdigit() and w.get("meaning")
        ]
        if numeric_word_rows:
            looks_shifted = all(
                any(ch.isalpha() for ch in (w.get("meaning") or ""))
                for w in numeric_word_rows
            )
            if looks_shifted:
                shifted_words = []
                for w in words:
                    if w.get("word", "").isdigit():
                        shifted_words.append({
                            "text_id": w.get("word", "").strip(),
                            "word": w.get("meaning", "").strip(),
                            "meaning": w.get("example", "").strip(),
                            "example": "",
                            "exam_korean": w.get("exam_korean", ""),
                            "is_learned": w.get("is_learned", 0),
                        })
                    else:
                        shifted_words.append(w)
                words = shifted_words

        # 최소 유효성: 단어/뜻이 비어있는 행 제거
        words = [w for w in words if w.get("word") and w.get("meaning")]
        if not words:
            return jsonify({"error": "유효한 단어/뜻 데이터가 없습니다."}), 400

        selected_fixed_text = text_id and text_id not in {'AUTO_BULK', '__AUTO_BULK__', 'BULK'}
        for w in words:
            row_text_id = (w.get("text_id") or "").strip()
            if selected_fixed_text:
                w["target_text_id"] = text_id
            else:
                w["target_text_id"] = row_text_id or 'BULK'

        target_ids = sorted({w["target_text_id"] for w in words})

        # 대상 본문 메타 조회
        text_meta = {}
        if target_ids:
            id_params = {f"tid{i}": tid for i, tid in enumerate(target_ids)}
            placeholders = ', '.join([f":tid{i}" for i in range(len(target_ids))])
            title_rows = db.session.execute(
                text(f"SELECT id, title, language FROM text_records_rows WHERE id IN ({placeholders})"),
                id_params
            ).fetchall()
            text_meta = {
                r.id: {
                    "title": (r.title or "(제목 없음)"),
                    "language": normalize_language_value(getattr(r, 'language', None) or 'english'),
                }
                for r in title_rows
            }

        # 없는 본문은 자동 생성
        now = now_kst()
        for tid in target_ids:
            if tid in text_meta:
                continue

            if tid == 'BULK':
                default_title = '엑셀 대량등록'
                default_content = '엑셀/붙여넣기 대량 단어 등록용 본문'
                default_source = 'BULK_UPLOAD'
            else:
                default_title = f'{tid} 자동등록'
                default_content = f'{tid} 본문 ID로 대량 단어 등록'
                default_source = 'MULTI_BULK_UPLOAD'

            db.session.execute(text("""
                INSERT INTO text_records_rows
                    (id, title, content, source, language, word_count, created_at, updated_at)
                VALUES
                    (:id, :title, :content, :source, :language, 0, :now, :now)
            """), {
                "id": tid,
                "title": default_title,
                "content": default_content,
                "source": default_source,
                "language": word_language_fallback,
                "now": now,
            })
            text_meta[tid] = {"title": default_title, "language": word_language_fallback}

        # ✅ 현재 가장 큰 id 값 가져오기
        last_id_query = text("SELECT MAX(CAST(id AS INT)) AS max_id FROM words_rows")
        result = db.session.execute(last_id_query).fetchone()
        current_max_id = result.max_id or 0  # 없으면 0부터 시작

        inserted_by_text = {}

        for w in words:
            current_max_id += 1  # +1 증가
            target_text_id = w.get("target_text_id", 'BULK')
            text_info = text_meta.get(target_text_id, {})
            text_title = text_info.get("title", "(제목 없음)")
            word_language = normalize_language_value(text_info.get("language") or word_language_fallback)
            insert_query = text("""
                INSERT INTO words_rows
                    (id, word, meaning, is_learned, text_id, text_title, language,
                     added_at, created_at, updated_at, sentence, exam_korean)
                VALUES
                    (:id, :word, :meaning, :is_learned, :text_id, :text_title, :language,
                     :now, :now, :now, :example, :exam_korean)
            """)
            db.session.execute(insert_query, {
                "id": str(current_max_id),
                "word": w["word"],
                "meaning": w["meaning"],
                "is_learned": w.get("is_learned", 0),
                "text_id": target_text_id,
                "text_title": text_title,
                "language": word_language,
                "now": now,
                "example": w.get("example", ""),
                "exam_korean": w.get("exam_korean", "")
            })
            inserted_by_text[target_text_id] = inserted_by_text.get(target_text_id, 0) + 1

        db.session.commit()
        summary = ', '.join([f"{tid}:{cnt}개" for tid, cnt in sorted(inserted_by_text.items())])
        return jsonify({"message": f"단어 업로드 완료 ({summary})"})

    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

# ✅ 텍스트 제목 리스트 반환 (text_records_rows 기준)
@app.route('/get_text_titles')
@login_required
def get_text_titles():
    is_admin = session.get('is_admin', False)
    
    # 관리자는 항상 모든 텍스트를 볼 수 있음
    if is_admin:
        query = text("SELECT id, title, source FROM text_records_rows ORDER BY title ASC")
        result = db.session.execute(query).fetchall()
        return jsonify([{"id": r.id, "title": r.title, "source": r.source} for r in result])
    
    # 일반 사용자는 자신의 출처에 해당하는 텍스트만
    user_sources = get_user_sources()
    if not user_sources:
        return jsonify([])
    
    source_params = {f'src{i}': src for i, src in enumerate(user_sources)}
    source_placeholders = ', '.join([f':src{i}' for i in range(len(user_sources))])
    
    query = text(f"SELECT id, title, source FROM text_records_rows WHERE source IN ({source_placeholders}) ORDER BY title ASC")
    result = db.session.execute(query, source_params).fetchall()
    return jsonify([{"id": r.id, "title": r.title, "source": r.source} for r in result])


# ✅ 특정 텍스트의 단어 목록 반환
@app.route('/get_words_by_text/<text_id>')
def get_words_by_text(text_id):
    query = text("""
        SELECT id, word, meaning, ISNULL(is_learned, 0) AS is_learned, sentence AS example, exam_korean
        FROM words_rows
        WHERE text_id = :text_id
        ORDER BY
            CASE WHEN TRY_CONVERT(DATETIME2, added_at) IS NULL THEN 1 ELSE 0 END,
            TRY_CONVERT(DATETIME2, added_at) ASC,
            CASE WHEN TRY_CONVERT(DATETIME2, created_at) IS NULL THEN 1 ELSE 0 END,
            TRY_CONVERT(DATETIME2, created_at) ASC,
            CASE WHEN TRY_CONVERT(INT, id) IS NULL THEN 1 ELSE 0 END,
            TRY_CONVERT(INT, id) ASC,
            id ASC
    """)
    result = db.session.execute(query, {"text_id": text_id}).fetchall()
    return jsonify([{
        "id": r.id, 
        "word": r.word, 
        "meaning": r.meaning,
        "is_learned": int(r.is_learned or 0),
        "example": r.example or "",
        "exam_korean": r.exam_korean or ""
    } for r in result])


@app.route('/print_words/<text_id>')
@login_required
def print_words(text_id):
    """Render a print-friendly page that users can save as PDF from the browser print dialog."""
    known_filter = request.args.get('known', 'all')
    layout = request.args.get('layout', 'card')
    if known_filter not in {'all', 'exclude', 'only'}:
        known_filter = 'all'
    if layout not in {'card', 'labeled'}:
        layout = 'card'

    filter_sql = ''
    if known_filter == 'exclude':
        filter_sql = 'AND ISNULL(is_learned, 0) = 0'
    elif known_filter == 'only':
        filter_sql = 'AND ISNULL(is_learned, 0) = 1'

    words_query = text(f"""
        SELECT word, meaning, sentence AS example, ISNULL(is_learned, 0) AS is_learned
        FROM words_rows
        WHERE text_id = :text_id
        {filter_sql}
        ORDER BY word ASC
    """)
    rows = db.session.execute(words_query, {"text_id": text_id}).fetchall()

    meta_query = text("""
        SELECT title, source
        FROM text_records_rows
        WHERE id = :text_id
    """)
    meta = db.session.execute(meta_query, {"text_id": text_id}).fetchone()

    filter_label_map = {
        'all': '전체 단어',
        'exclude': '아는 단어 제외',
        'only': '아는 단어만'
    }

    template_name = 'word_print_labeled.html' if layout == 'labeled' else 'word_print.html'

    return render_template(
        template_name,
        text_id=text_id,
        text_title=meta.title if meta else '(제목 없음)',
        source=meta.source if meta else '-',
        known_filter=known_filter,
        known_filter_label=filter_label_map[known_filter],
        words=[{
            'word': r.word,
            'meaning': r.meaning,
            'example': r.example or '',
            'is_learned': int(r.is_learned or 0)
        } for r in rows]
    )


@app.route('/print_source_words')
@login_required
def print_source_words():
    """Render a print-friendly page that shows words only for a selected source."""
    source = (request.args.get('source') or '').strip()
    if not source:
        return "출처가 선택되지 않았습니다.", 400

    is_admin = session.get('is_admin', False)
    if not is_admin:
        allowed_sources = set(get_user_sources())
        if source not in allowed_sources:
            return "해당 출처에 접근 권한이 없습니다.", 403

    query = text("""
        SELECT
            t.id AS text_id,
            t.title,
            w.word
        FROM words_rows w
        INNER JOIN text_records_rows t ON t.id = w.text_id
        WHERE t.source = :source
          AND w.word IS NOT NULL
          AND LTRIM(RTRIM(w.word)) <> ''
        ORDER BY
            CASE WHEN TRY_CONVERT(INT, t.title) IS NULL THEN 1 ELSE 0 END,
            TRY_CONVERT(INT, t.title),
            t.title,
            w.word
    """)
    rows = db.session.execute(query, {"source": source}).fetchall()

    grouped = []
    current_title = None
    current_text_id = None
    current_words = []

    for r in rows:
        title = (r.title or '(제목 없음)').strip() if isinstance(r.title, str) else (r.title or '(제목 없음)')
        text_id = r.text_id
        word = str(r.word or '').strip()
        if not word:
            continue

        if current_title != title or current_text_id != text_id:
            if current_title is not None:
                grouped.append({
                    'text_id': current_text_id,
                    'title': current_title,
                    'words': current_words,
                    'count': len(current_words),
                })
            current_title = title
            current_text_id = text_id
            current_words = []

        current_words.append(word)

    if current_title is not None:
        grouped.append({
            'text_id': current_text_id,
            'title': current_title,
            'words': current_words,
            'count': len(current_words),
        })

    total_count = sum(g['count'] for g in grouped)
    return render_template(
        'word_print_source_words.html',
        source=source,
        groups=grouped,
        total_count=total_count,
    )



# ✅ 단어 수정
@app.route('/update_word', methods=['POST'])
def update_word():
    data = request.get_json()
    word_id = data.get('id')
    word = data.get('word')
    meaning = data.get('meaning')
    example = data.get('example', '')
    is_learned = data.get('is_learned', False)

    query = text("""
        UPDATE words_rows
        SET word = :word,
            meaning = :meaning,
            sentence = :example,
            is_learned = :is_learned,
            updated_at = DATEADD(hour, 9, SYSUTCDATETIME())
        WHERE id = :id
    """)
    db.session.execute(query, {"id": word_id, "word": word, "meaning": meaning, "example": example, "is_learned": is_learned})
    db.session.commit()
    return jsonify({"message": "단어가 수정되었습니다."})
# ✅ 단어 삭제
@app.route('/delete_word/<word_id>', methods=['DELETE'])
def delete_word(word_id):
    try:
        query = text("DELETE FROM words_rows WHERE id = :id")
        result = db.session.execute(query, {"id": word_id})
        db.session.commit()

        if result.rowcount and result.rowcount > 0:
            return jsonify({"ok": True, "success": True, "message": "단어가 삭제되었습니다."})

        return jsonify({"ok": False, "success": False, "error": "삭제할 단어를 찾지 못했습니다."}), 404
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "success": False, "error": str(e)}), 500

@app.route('/get_sources')
@login_required
def get_sources():
    """text_records_rows 테이블의 모든 출처 반환 (관리자는 전체, 일반 사용자는 본인 출처만)"""
    is_admin = session.get('is_admin', False)
    
    if is_admin:
        # 관리자는 모든 출처를 볼 수 있음
        query = text("SELECT DISTINCT source FROM text_records_rows WHERE source IS NOT NULL ORDER BY source")
        result = db.session.execute(query).fetchall()
        return jsonify([{"source": r.source} for r in result])
    else:
        # 일반 사용자는 자신의 출처만
        user_sources = get_user_sources()
        return jsonify([{"source": src} for src in sorted(user_sources)])


@app.route("/api/word/learned", methods=["POST"])
def api_word_learned():
    try:
        data = request.get_json(force=True)
        word_id = int(data["word_id"])
        is_learned = 1 if data["is_learned"] else 0

        db.session.execute(text("""
            UPDATE words_rows
            SET is_learned = :is_learned,
                updated_at = DATEADD(hour, 9, SYSUTCDATETIME())
            WHERE id = :word_id
        """), {"is_learned": is_learned, "word_id": word_id})

        db.session.commit()
        return jsonify({"ok": True})

    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/get_titles_by_source/<source>')
def get_titles_by_source(source):
    query = text("""
        SELECT id, title
        FROM text_records_rows
        WHERE source = :source
        ORDER BY title ASC
    """)
    result = db.session.execute(query, {"source": source}).fetchall()
    return jsonify([{"id": r[0], "title": r[1]} for r in result])


# ✅ API: get unlearned words across multiple texts
from sqlalchemy import or_

@app.route('/api/unlearned_words', methods=['POST'])
def api_unlearned_words():
    data = request.get_json(force=True)
    text_ids = data.get('text_ids', [])
    if not text_ids:
        return jsonify({"error": "텍스트를 하나 이상 선택하세요."}), 400

    # Use ORM filter to find words where is_learned is False or NULL
    rows = WordsRow.query.filter(WordsRow.text_id.in_(text_ids)).filter(
        or_(WordsRow.is_learned == False, WordsRow.is_learned.is_(None))
    ).all()

    return jsonify([
        {"id": w.id, "word": w.word, "meaning": w.meaning, "text_title": w.text_title}
        for w in rows
    ])


# ✅ API: add a single word from text view (idempotent)
@app.route('/api/add_word', methods=['POST'])
def api_add_word():
    data = request.get_json(force=True)
    text_id = data.get('text_id')
    word = (data.get('word') or '').strip()
    meaning = (data.get('meaning') or '').strip()
    example = (data.get('example') or '').strip()
    if not text_id or not word:
        return jsonify({"error": "text_id and word are required"}), 400

    # check if already exists
    exists = db.session.execute(text("SELECT id FROM words_rows WHERE text_id = :text_id AND word = :word"), {"text_id": text_id, "word": word}).fetchone()
    if exists:
        return jsonify({"ok": True, "created": False, "id": exists.id})

    # get text title
    r = db.session.execute(text("SELECT title FROM text_records_rows WHERE id = :id"), {"id": text_id}).fetchone()
    text_title = r.title if r else "(제목 없음)"

    # new id
    last = db.session.execute(text("SELECT MAX(CAST(id AS INT)) AS max_id FROM words_rows")).fetchone()
    new_id = str((last.max_id or 0) + 1)
    now = now_kst()

    insert_q = text("""
        INSERT INTO words_rows
            (id, word, meaning, is_learned, text_id, text_title, added_at, created_at, updated_at, example)
        VALUES
            (:id, :word, :meaning, 0, :text_id, :text_title, :now, :now, :now, :example)
    """)

    db.session.execute(insert_q, {"id": new_id, "word": word, "meaning": meaning, "text_id": text_id, "text_title": text_title, "now": now, "example": example})
    db.session.commit()

    return jsonify({"ok": True, "created": True, "id": new_id, "word": word})


# ✅ API: remove a single word (by text_id + word)
@app.route('/api/remove_word', methods=['POST'])
def api_remove_word():
    data = request.get_json(force=True)
    text_id = data.get('text_id')
    word = (data.get('word') or '').strip()
    if not text_id or not word:
        return jsonify({"error": "text_id and word are required"}), 400

    # count existing
    cnt_row = db.session.execute(text("SELECT COUNT(*) AS cnt FROM words_rows WHERE text_id = :text_id AND word = :word"), {"text_id": text_id, "word": word}).fetchone()
    cnt = cnt_row.cnt if hasattr(cnt_row, 'cnt') else (cnt_row[0] if cnt_row else 0)
    if cnt == 0:
        return jsonify({"ok": True, "deleted": False, "deleted_count": 0})

    db.session.execute(text("DELETE FROM words_rows WHERE text_id = :text_id AND word = :word"), {"text_id": text_id, "word": word})
    db.session.commit()
    return jsonify({"ok": True, "deleted": True, "deleted_count": cnt})

# ✅ 문제 풀기 페이지
@app.route('/exam_questions')
@login_required
def exam_questions():
    """문제 풀기 메인 페이지"""
    # 카테고리 목록 가져오기
    categories = db.session.execute(text("""
        SELECT DISTINCT category 
        FROM exam_questions 
        WHERE category IS NOT NULL
        ORDER BY category
    """)).fetchall()
    
    category_list = [c.category for c in categories]
    return render_template('exam_questions.html', categories=category_list)

# ✅ 학습 문제 페이지 (빈칸 채우기)
@app.route('/study_questions')
@login_required
def study_questions():
    """학습 문제 메인 페이지 (빈칸 채우기)"""
    # 카테고리 목록 가져오기
    categories = db.session.execute(text("""
        SELECT DISTINCT category 
        FROM exam_answer 
        WHERE category IS NOT NULL
        ORDER BY category
    """)).fetchall()
    
    category_list = [c.category for c in categories]
    return render_template('study_questions.html', categories=category_list)

@app.route('/api/exam_questions', methods=['GET'])
@login_required
def api_get_exam_questions():
    """카테고리별 문제 가져오기"""
    category = request.args.get('category', '')
    
    if category:
        query = text("""
            SELECT id, category, number, question, choice_a, choice_b, choice_c, choice_d, answer
            FROM exam_questions
            WHERE category = :category
            ORDER BY number
        """)
        result = db.session.execute(query, {"category": category}).fetchall()
    else:
        query = text("""
            SELECT id, category, number, question, choice_a, choice_b, choice_c, choice_d, answer
            FROM exam_questions
            ORDER BY category, number
        """)
        result = db.session.execute(query).fetchall()
    
    questions = [{
        "id": r.id,
        "category": r.category,
        "number": r.number,
        "question": r.question,
        "choice_a": r.choice_a,
        "choice_b": r.choice_b,
        "choice_c": r.choice_c,
        "choice_d": r.choice_d,
        "answer": r.answer
    } for r in result]
    
    return jsonify(questions)

@app.route('/api/exam_result', methods=['POST'])
@login_required
def api_save_exam_result():
    """시험 결과 저장"""
    try:
        data = request.get_json()
        category = data.get('category', '')
        total = data.get('total_questions', 0)
        correct = data.get('correct_answers', 0)
        score = round((correct / total * 100) if total > 0 else 0, 2)
        
        # 결과 로그 (선택사항 - 나중에 exam_results 테이블 만들면 저장)
        return jsonify({
            "ok": True,
            "score": score,
            "message": f"{correct}/{total} 정답 ({score}점)"
        })
    except Exception as e:
        return jsonify({
            "ok": False,
            "error": str(e)
        }), 500

@app.route('/api/exam_questions', methods=['POST'])
@login_required
def api_add_exam_question():
    """문제 추가"""
    try:
        data = request.get_json()
        category = data.get('category', '').strip()
        number = data.get('number')
        question = data.get('question', '').strip()
        choice_a = data.get('choice_a', '').strip()
        choice_b = data.get('choice_b', '').strip()
        choice_c = data.get('choice_c', '').strip()
        choice_d = data.get('choice_d', '').strip()
        answer = data.get('answer', '').strip().upper()
        
        if not question or not answer:
            return jsonify({"error": "문제와 정답은 필수입니다."}), 400
        
        insert_query = text("""
            INSERT INTO exam_questions 
                (category, number, question, choice_a, choice_b, choice_c, choice_d, answer, created_at)
            VALUES 
                (:category, :number, :question, :choice_a, :choice_b, :choice_c, :choice_d, :answer, DATEADD(hour, 9, SYSUTCDATETIME()))
        """)
        db.session.execute(insert_query, {
            "category": category or None,
            "number": number,
            "question": question,
            "choice_a": choice_a or None,
            "choice_b": choice_b or None,
            "choice_c": choice_c or None,
            "choice_d": choice_d or None,
            "answer": answer
        })
        db.session.commit()
        
        return jsonify({"ok": True, "message": "문제가 추가되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/api/exam_questions/bulk', methods=['POST'])
@login_required
def api_bulk_add_exam_questions():
    """문제 일괄 추가"""
    try:
        data = request.get_json()
        questions = data.get('questions', [])
        
        if not questions:
            return jsonify({"error": "문제 데이터가 없습니다."}), 400
        
        insert_query = text("""
            INSERT INTO exam_questions 
                (category, number, question, choice_a, choice_b, choice_c, choice_d, answer, created_at)
            VALUES 
                (:category, :number, :question, :choice_a, :choice_b, :choice_c, :choice_d, :answer, DATEADD(hour, 9, SYSUTCDATETIME()))
        """)
        
        success_count = 0
        for q in questions:
            try:
                category = q.get('category', '').strip()
                number_str = str(q.get('number', '')).strip()
                number = int(number_str) if number_str and number_str.isdigit() else None
                question = q.get('question', '').strip()
                choice_a = q.get('choice_a', '').strip()
                choice_b = q.get('choice_b', '').strip()
                choice_c = q.get('choice_c', '').strip()
                choice_d = q.get('choice_d', '').strip()
                answer = q.get('answer', '').strip().upper()
                
                if not question or not answer:
                    continue
                
                db.session.execute(insert_query, {
                    "category": category or None,
                    "number": number,
                    "question": question,
                    "choice_a": choice_a or None,
                    "choice_b": choice_b or None,
                    "choice_c": choice_c or None,
                    "choice_d": choice_d or None,
                    "answer": answer
                })
                success_count += 1
            except Exception as e:
                print(f"문제 추가 실패: {e}")
                continue
        
        db.session.commit()
        
        return jsonify({"ok": True, "count": success_count, "message": f"{success_count}개의 문제가 추가되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/api/exam_questions/<int:question_id>', methods=['GET'])
@login_required
def api_get_exam_question(question_id):
    """특정 문제 조회"""
    try:
        query = text("""
            SELECT id, category, number, question, choice_a, choice_b, choice_c, choice_d, answer
            FROM exam_questions
            WHERE id = :id
        """)
        result = db.session.execute(query, {"id": question_id}).fetchone()
        
        if not result:
            return jsonify({"error": "문제를 찾을 수 없습니다."}), 404
        
        return jsonify({
            "id": result.id,
            "category": result.category,
            "number": result.number,
            "question": result.question,
            "choice_a": result.choice_a,
            "choice_b": result.choice_b,
            "choice_c": result.choice_c,
            "choice_d": result.choice_d,
            "answer": result.answer
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/exam_questions/<int:question_id>', methods=['PUT'])
@login_required
def api_update_exam_question(question_id):
    """문제 수정"""
    try:
        data = request.get_json()
        category = data.get('category', '').strip()
        number = data.get('number')
        question = data.get('question', '').strip()
        choice_a = data.get('choice_a', '').strip()
        choice_b = data.get('choice_b', '').strip()
        choice_c = data.get('choice_c', '').strip()
        choice_d = data.get('choice_d', '').strip()
        answer = data.get('answer', '').strip().upper()
        
        if not question or not answer:
            return jsonify({"error": "문제와 정답은 필수입니다."}), 400
        
        update_query = text("""
            UPDATE exam_questions
            SET category = :category,
                number = :number,
                question = :question,
                choice_a = :choice_a,
                choice_b = :choice_b,
                choice_c = :choice_c,
                choice_d = :choice_d,
                answer = :answer
            WHERE id = :id
        """)
        db.session.execute(update_query, {
            "id": question_id,
            "category": category or None,
            "number": number,
            "question": question,
            "choice_a": choice_a or None,
            "choice_b": choice_b or None,
            "choice_c": choice_c or None,
            "choice_d": choice_d or None,
            "answer": answer
        })
        db.session.commit()
        
        return jsonify({"ok": True, "message": "문제가 수정되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/api/exam_questions/<int:question_id>', methods=['DELETE'])
@login_required
def api_delete_exam_question(question_id):
    """문제 삭제"""
    try:
        delete_query = text("DELETE FROM exam_questions WHERE id = :id")
        db.session.execute(delete_query, {"id": question_id})
        db.session.commit()
        
        return jsonify({"ok": True, "message": "문제가 삭제되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

# ============================================
# 학습 문제 (빈칸 채우기) API
# ============================================

@app.route('/api/study_questions', methods=['GET'])
@login_required
def api_get_study_questions():
    """카테고리별 학습 문제 가져오기"""
    category = request.args.get('category', '')
    
    if category:
        query = text("""
            SELECT id, category, number, question, correct_word, meaning
            FROM exam_answer
            WHERE category = :category
            ORDER BY number
        """)
        result = db.session.execute(query, {"category": category}).fetchall()
    else:
        query = text("""
            SELECT id, category, number, question, correct_word, meaning
            FROM exam_answer
            ORDER BY category, number
        """)
        result = db.session.execute(query).fetchall()
    
    questions = [{
        "id": r.id,
        "category": r.category,
        "number": r.number,
        "question": r.question,
        "correct_word": r.correct_word,
        "meaning": r.meaning
    } for r in result]
    
    return jsonify(questions)

@app.route('/api/study_questions', methods=['POST'])
@login_required
def api_add_study_question():
    """학습 문제 추가"""
    try:
        data = request.get_json()
        category = data.get('category', '').strip()
        number = data.get('number')
        question = data.get('question', '').strip()
        correct_word = data.get('correct_word', '').strip()
        meaning = data.get('meaning', '').strip()
        
        if not question or not correct_word:
            return jsonify({"error": "문제와 정답은 필수입니다."}), 400
        
        insert_query = text("""
            INSERT INTO exam_answer 
                (category, number, question, correct_word, meaning)
            VALUES 
                (:category, :number, :question, :correct_word, :meaning)
        """)
        db.session.execute(insert_query, {
            "category": category or None,
            "number": number,
            "question": question,
            "correct_word": correct_word,
            "meaning": meaning or None
        })
        db.session.commit()
        
        return jsonify({"ok": True, "message": "문제가 추가되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/api/study_questions/bulk', methods=['POST'])
@login_required
def api_bulk_add_study_questions():
    """학습 문제 일괄 추가"""
    try:
        data = request.get_json()
        questions = data.get('questions', [])
        
        if not questions:
            return jsonify({"error": "문제 데이터가 없습니다."}), 400
        
        insert_query = text("""
            INSERT INTO exam_answer 
                (category, number, question, correct_word, meaning)
            VALUES 
                (:category, :number, :question, :correct_word, :meaning)
        """)
        
        success_count = 0
        for q in questions:
            try:
                category = q.get('category', '').strip()
                number_str = str(q.get('number', '')).strip()
                number = int(number_str) if number_str and number_str.isdigit() else None
                question = q.get('question', '').strip()
                correct_word = q.get('correct_word', '').strip()
                meaning = q.get('meaning', '').strip()
                
                if not question or not correct_word:
                    continue
                
                db.session.execute(insert_query, {
                    "category": category or None,
                    "number": number,
                    "question": question,
                    "correct_word": correct_word,
                    "meaning": meaning or None
                })
                success_count += 1
            except Exception as e:
                print(f"문제 추가 실패: {e}")
                continue
        
        db.session.commit()
        
        return jsonify({"ok": True, "count": success_count, "message": f"{success_count}개의 문제가 추가되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/api/study_questions/<int:question_id>', methods=['GET'])
@login_required
def api_get_study_question(question_id):
    """특정 학습 문제 조회"""
    try:
        query = text("""
            SELECT id, category, number, question, correct_word, meaning
            FROM exam_answer
            WHERE id = :id
        """)
        result = db.session.execute(query, {"id": question_id}).fetchone()
        
        if not result:
            return jsonify({"error": "문제를 찾을 수 없습니다."}), 404
        
        return jsonify({
            "id": result.id,
            "category": result.category,
            "number": result.number,
            "question": result.question,
            "correct_word": result.correct_word,
            "meaning": result.meaning
        })
    except Exception as e:
        return jsonify({"error": str(e)}), 500

@app.route('/api/study_questions/<int:question_id>', methods=['PUT'])
@login_required
def api_update_study_question(question_id):
    """학습 문제 수정"""
    try:
        data = request.get_json()
        category = data.get('category', '').strip()
        number = data.get('number')
        question = data.get('question', '').strip()
        correct_word = data.get('correct_word', '').strip()
        meaning = data.get('meaning', '').strip()
        
        if not question or not correct_word:
            return jsonify({"error": "문제와 정답은 필수입니다."}), 400
        
        update_query = text("""
            UPDATE exam_answer
            SET category = :category,
                number = :number,
                question = :question,
                correct_word = :correct_word,
                meaning = :meaning
            WHERE id = :id
        """)
        db.session.execute(update_query, {
            "id": question_id,
            "category": category or None,
            "number": number,
            "question": question,
            "correct_word": correct_word,
            "meaning": meaning or None
        })
        db.session.commit()
        
        return jsonify({"ok": True, "message": "문제가 수정되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

@app.route('/api/study_questions/<int:question_id>', methods=['DELETE'])
@login_required
def api_delete_study_question(question_id):
    """학습 문제 삭제"""
    try:
        delete_query = text("DELETE FROM exam_answer WHERE id = :id")
        db.session.execute(delete_query, {"id": question_id})
        db.session.commit()
        
        return jsonify({"ok": True, "message": "문제가 삭제되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500

# ✅ 사용자 관리 API
@app.route('/api/users', methods=['GET'])
@login_required
def api_get_users():
    """모든 사용자-소스 매핑 목록 조회"""
    users = WordUser.query.order_by(WordUser.user_name, WordUser.source).all()
    return jsonify([{
        "id": u.id,
        "user_name": u.user_name,
        "source": u.source
    } for u in users])

@app.route('/api/users', methods=['POST'])
@login_required
def api_add_user():
    """사용자-소스 매핑 추가"""
    try:
        data = request.get_json()
        user_name = data.get('user_name', '').strip()
        source = data.get('source', '').strip()
        
        if not user_name or not source:
            return jsonify({"error": "사용자명과 소스를 모두 입력하세요."}), 400
        
        # 중복 체크
        exists = WordUser.query.filter_by(user_name=user_name, source=source).first()
        if exists:
            return jsonify({"error": "이미 등록된 사용자-소스 조합입니다."}), 400
        
        new_user = WordUser(user_name=user_name, source=source)
        db.session.add(new_user)
        db.session.commit()
        
        return jsonify({
            "ok": True,
            "id": new_user.id,
            "user_name": new_user.user_name,
            "source": new_user.source
        })
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@app.route('/api/users/<int:user_id>', methods=['PUT'])
@login_required
def api_update_user(user_id):
    """사용자-소스 매핑 수정"""
    try:
        data = request.get_json()
        user_name = data.get('user_name', '').strip()
        source = data.get('source', '').strip()
        
        if not user_name or not source:
            return jsonify({"error": "사용자명과 소스를 모두 입력하세요."}), 400
        
        user = WordUser.query.get(user_id)
        if not user:
            return jsonify({"error": "사용자를 찾을 수 없습니다."}), 404
        
        # 중복 체크 (본인 제외)
        exists = WordUser.query.filter(
            WordUser.user_name == user_name,
            WordUser.source == source,
            WordUser.id != user_id
        ).first()
        if exists:
            return jsonify({"error": "이미 등록된 사용자-소스 조합입니다."}), 400
        
        user.user_name = user_name
        user.source = source
        db.session.commit()
        
        return jsonify({"ok": True, "message": "수정되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

@app.route('/api/users/<int:user_id>', methods=['DELETE'])
@login_required
def api_delete_user(user_id):
    """사용자-소스 매핑 삭제"""
    try:
        user = WordUser.query.get(user_id)
        if not user:
            return jsonify({"error": "사용자를 찾을 수 없습니다."}), 404
        
        db.session.delete(user)
        db.session.commit()
        
        return jsonify({"ok": True, "message": "삭제되었습니다."})
    except Exception as e:
        db.session.rollback()
        return jsonify({"error": str(e)}), 500

# ✅ 디버그: 테스트 기록의 user_id 확인
@app.route('/debug/test_records')
@login_required
def debug_test_records():
    """디버그용: 최근 10개 테스트 기록의 user_id 확인"""
    records = db.session.execute(text("""
        SELECT TOP 10 id, test_name, user_id, completed_at
        FROM test_records_rows
        ORDER BY completed_at DESC
    """)).fetchall()
    
    result = [{
        "id": r.id,
        "test_name": r.test_name,
        "user_id": r.user_id,
        "completed_at": str(r.completed_at)
    } for r in records]
    
    return jsonify({
        "current_session_user_id": session.get('db_user_id'),
        "current_session_user_name": session.get('user_name'),
        "is_admin": session.get('is_admin'),
        "recent_records": result
    })


# ✅ 스펠링 테스트 페이지
@app.route('/spelling_test')
@login_required
def spelling_test():
    """스펠링 테스트 페이지 - 한글 뜻을 보고 영어 스펠링 입력"""
    # 사용자가 등록한 출처 목록
    user_sources = get_user_sources()
    
    if not user_sources:
        return render_template('spelling_test.html', texts=[], sources=[])
    
    # IN 절을 위한 파라미터 생성
    source_params = {f'src{i}': src for i, src in enumerate(user_sources)}
    source_placeholders = ', '.join([f':src{i}' for i in range(len(user_sources))])
    
    query = text(f"""
        SELECT id, title, source
        FROM text_records_rows
        WHERE source IN ({source_placeholders})
        ORDER BY source ASC, title ASC
    """)
    
    texts = db.session.execute(query, source_params).fetchall()
    text_list = [{"id": t.id, "title": t.title, "source": t.source} for t in texts]
    
    return render_template('spelling_test.html', texts=text_list, sources=user_sources)

# ✅ 스펠링 테스트용 단어 가져오기 API
@app.route('/api/spelling_test/words/<text_id>')
@login_required
def get_spelling_test_words(text_id):
    """텍스트 ID로 암기하지 않은 단어 중 선택한 개수(10/20/30)만큼 랜덤 출제"""
    requested_count = request.args.get('count', '10')
    try:
        question_count = int(requested_count)
    except (TypeError, ValueError):
        question_count = 10

    if question_count not in (10, 20, 30):
        question_count = 10

    # 암기하지 않은 단어 총 개수 확인
    count_query = text("""
        SELECT COUNT(*) as total
        FROM words_rows
        WHERE text_id = :text_id 
        AND (is_learned IS NULL OR is_learned = 0)
    """)
    total_count = db.session.execute(count_query, {"text_id": text_id}).fetchone().total
    
    # 랜덤으로 최대 question_count개 가져오기
    query = text(f"""
        SELECT TOP {question_count} id, word, meaning, sentence AS example
        FROM words_rows
        WHERE text_id = :text_id 
        AND (is_learned IS NULL OR is_learned = 0)
        ORDER BY NEWID()
    """)
    
    results = db.session.execute(query, {"text_id": text_id}).fetchall()
    
    word_list = [{
        "id": r.id,
        "word": r.word.strip().lower(),  # 소문자로 통일
        "meaning": r.meaning,
        "example": (r.example or '').strip(),
        "length": len(r.word.strip())
    } for r in results if r.word and r.word.strip()]
    
    return jsonify({
        "words": word_list,
        "total_unlearned": total_count,
        "selected_count": len(word_list)
        
    })


# ============================================
# 한자 학습 기능
# ============================================

# ✅ 한자 학습 메인 페이지
@app.route('/chinese')
@login_required
def chinese_words():
    """한자 단어 학습 메인 페이지"""
    user_sources = get_user_sources()
    is_admin = session.get('is_admin', False)
    
    # 관리자는 모든 한자를 볼 수 있음
    if is_admin or not user_sources:
        query = text("""
            SELECT id, word, meaning, pronunciation, is_learned, text_title, added_at
            FROM words_rows
            WHERE language = 'chinese'
            ORDER BY added_at DESC
        """)
        result = db.session.execute(query).fetchall()
    else:
        # IN 절을 위한 파라미터 생성
        source_params = {f'src{i}': src for i, src in enumerate(user_sources)}
        source_placeholders = ', '.join([f':src{i}' for i in range(len(user_sources))])
        
        # 한자 단어 목록 조회 (language='chinese')
        query = text(f"""
            SELECT id, word, meaning, pronunciation, is_learned, text_title, added_at
            FROM words_rows
            WHERE language = 'chinese'
            AND (text_title IN ({source_placeholders}) OR text_title IS NULL)
            ORDER BY added_at DESC
        """)
        
        result = db.session.execute(query, source_params).fetchall()
    
    # Row 객체를 딕셔너리로 변환
    chinese_list = [{
        'id': r.id,
        'word': r.word,
        'meaning': r.meaning,
        'pronunciation': r.pronunciation,
        'is_learned': r.is_learned,
        'text_title': r.text_title,
        'added_at': str(r.added_at) if r.added_at else None
    } for r in result]
    
    return render_template('chinese_words.html', 
                           chinese_list=chinese_list, 
                           sources=user_sources)


# ✅ API: 한자 단어 추가
@app.route('/api/add_chinese_word', methods=['POST'])
@login_required
def api_add_chinese_word():
    """한자 단어 추가 API"""
    data = request.get_json(force=True)
    word = (data.get('word') or '').strip()  # 한자
    meaning = (data.get('meaning') or '').strip()  # 뜻
    pronunciation = (data.get('pronunciation') or '').strip()  # 발음 (훈독/음독)
    source = (data.get('source') or '').strip()  # 출처
    
    if not word or not meaning:
        return jsonify({"error": "한자와 뜻은 필수입니다"}), 400
    
    # meaning을 "뜻 음" 형식으로 결합
    if pronunciation:
        combined_meaning = f"{meaning} {pronunciation}"
    else:
        combined_meaning = meaning
    
    # 중복 체크
    exists = db.session.execute(
        text("SELECT id FROM words_rows WHERE word = :word AND language = 'chinese'"),
        {"word": word}
    ).fetchone()
    
    if exists:
        return jsonify({"error": "이미 등록된 한자입니다", "ok": False}), 400
    
    # 새 ID 생성
    last = db.session.execute(text("SELECT MAX(CAST(id AS INT)) AS max_id FROM words_rows")).fetchone()
    new_id = str((last.max_id or 0) + 1)
    now = now_kst()
    
    # 한자 단어 추가
    insert_q = text("""
        INSERT INTO words_rows
            (id, word, meaning, pronunciation, language, is_learned, text_title, added_at, created_at, updated_at)
        VALUES
            (:id, :word, :meaning, :pronunciation, 'chinese', 0, :source, :now, :now, :now)
    """)
    
    db.session.execute(insert_q, {
        "id": new_id,
        "word": word,
        "meaning": combined_meaning,
        "pronunciation": pronunciation,
        "source": source,
        "now": now
    })
    db.session.commit()
    
    return jsonify({"ok": True, "created": True, "id": new_id, "word": word})


# ✅ API: 한자 단어 일괄 업로드
@app.route('/api/upload_chinese_words', methods=['POST'])
@login_required
def api_upload_chinese_words():
    """한자 단어 일괄 업로드 API"""
    try:
        data = request.get_json(force=True)
        words = data.get('words', [])
        source = data.get('source', '').strip()
        
        if not words:
            return jsonify({"error": "한자 데이터가 없습니다"}), 400
        
        # 현재 가장 큰 id 값 가져오기
        last = db.session.execute(text("SELECT MAX(CAST(id AS INT)) AS max_id FROM words_rows")).fetchone()
        current_max_id = last.max_id or 0
        now = now_kst()
        
        success_count = 0
        skipped_count = 0
        
        for w in words:
            word = (w.get('word') or '').strip()
            meaning = (w.get('meaning') or '').strip()
            pronunciation = (w.get('pronunciation') or '').strip()
            
            if not word or not meaning:
                skipped_count += 1
                continue
            
            # meaning을 "뜻 음" 형식으로 결합
            if pronunciation:
                combined_meaning = f"{meaning} {pronunciation}"
            else:
                combined_meaning = meaning
            
            # 중복 체크
            exists = db.session.execute(
                text("SELECT id FROM words_rows WHERE word = :word AND language = 'chinese'"),
                {"word": word}
            ).fetchone()
            
            if exists:
                skipped_count += 1
                continue
            
            current_max_id += 1
            
            insert_q = text("""
                INSERT INTO words_rows
                    (id, word, meaning, pronunciation, language, is_learned, text_title, added_at, created_at, updated_at)
                VALUES
                    (:id, :word, :meaning, :pronunciation, 'chinese', 0, :source, :now, :now, :now)
            """)
            
            db.session.execute(insert_q, {
                "id": str(current_max_id),
                "word": word,
                "meaning": combined_meaning,
                "pronunciation": pronunciation,
                "source": source,
                "now": now
            })
            success_count += 1
        
        db.session.commit()
        
        return jsonify({
            "ok": True,
            "success_count": success_count,
            "skipped_count": skipped_count,
            "message": f"{success_count}개 추가, {skipped_count}개 건너뜀"
        })
        
    except Exception as e:
        db.session.rollback()
        return jsonify({"ok": False, "error": str(e)}), 500


# ✅ API: 한자 단어 수정
@app.route('/api/update_chinese_word/<word_id>', methods=['PUT'])
@login_required
def api_update_chinese_word(word_id):
    """한자 단어 수정 API"""
    data = request.get_json(force=True)
    word = (data.get('word') or '').strip()
    meaning = (data.get('meaning') or '').strip()
    pronunciation = (data.get('pronunciation') or '').strip()
    
    if not word or not meaning:
        return jsonify({"error": "한자와 뜻은 필수입니다"}), 400
    
    now = now_kst()
    
    update_q = text("""
        UPDATE words_rows
        SET word = :word,
            meaning = :meaning,
            pronunciation = :pronunciation,
            updated_at = :now
        WHERE id = :id AND language = 'chinese'
    """)
    
    result = db.session.execute(update_q, {
        "id": word_id,
        "word": word,
        "meaning": meaning,
        "pronunciation": pronunciation,
        "now": now
    })
    db.session.commit()
    
    if result.rowcount == 0:
        return jsonify({"error": "한자를 찾을 수 없습니다"}), 404
    
    return jsonify({"ok": True, "updated": True})


# ✅ API: 한자 단어 삭제
@app.route('/api/delete_chinese_word/<word_id>', methods=['DELETE'])
@login_required
def api_delete_chinese_word(word_id):
    """한자 단어 삭제 API"""
    delete_q = text("DELETE FROM words_rows WHERE id = :id AND language = 'chinese'")
    result = db.session.execute(delete_q, {"id": word_id})
    db.session.commit()
    
    if result.rowcount == 0:
        return jsonify({"error": "한자를 찾을 수 없습니다"}), 404
    
    return jsonify({"ok": True, "deleted": True})


# ✅ API: 한자 암기 여부 토글
@app.route('/api/toggle_chinese_learned/<word_id>', methods=['POST'])
@login_required
def api_toggle_chinese_learned(word_id):
    """한자 암기 상태 토글 API"""
    # 현재 상태 조회
    current = db.session.execute(
        text("SELECT is_learned FROM words_rows WHERE id = :id AND language = 'chinese'"),
        {"id": word_id}
    ).fetchone()
    
    if not current:
        return jsonify({"error": "한자를 찾을 수 없습니다"}), 404
    
    new_status = not bool(current.is_learned)
    now = now_kst()
    
    update_q = text("""
        UPDATE words_rows
        SET is_learned = :is_learned, updated_at = :now
        WHERE id = :id AND language = 'chinese'
    """)
    
    db.session.execute(update_q, {
        "id": word_id,
        "is_learned": new_status,
        "now": now
    })
    db.session.commit()
    
    return jsonify({"ok": True, "is_learned": new_status})


# ✅ 한자 테스트 페이지 (미암기 단어)
@app.route('/chinese/test')
@login_required
def chinese_test():
    """한자 테스트 페이지 (미암기 단어만)"""
    user_sources = get_user_sources()
    is_admin = session.get('is_admin', False)
    
    # 관리자는 모든 한자를 볼 수 있음
    if is_admin or not user_sources:
        query = text("""
            SELECT id, word, meaning, pronunciation
            FROM words_rows
            WHERE language = 'chinese'
            AND (is_learned = 0 OR is_learned IS NULL)
            ORDER BY NEWID()
        """)
        words = db.session.execute(query).fetchall()
    else:
        source_params = {f'src{i}': src for i, src in enumerate(user_sources)}
        source_placeholders = ', '.join([f':src{i}' for i in range(len(user_sources))])
        
        # 미암기 한자 조회
        query = text(f"""
            SELECT id, word, meaning, pronunciation
            FROM words_rows
            WHERE language = 'chinese'
            AND (is_learned = 0 OR is_learned IS NULL)
            AND (text_title IN ({source_placeholders}) OR text_title IS NULL)
            ORDER BY NEWID()
        """)
        
        words = db.session.execute(query, source_params).fetchall()
    
    word_list = [{"id": w.id, "word": w.word, "meaning": w.meaning, "pronunciation": w.pronunciation} for w in words]
    
    return render_template('chinese_test.html', words=word_list, count=len(word_list))


# ✅ 서버 실행
if __name__ == '__main__':
    app.run(debug=True, host='0.0.0.0', port=5000)
