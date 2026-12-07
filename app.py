"""
CSUBot Flask backend.

Run locally with `.venv/bin/python app.py` or on HPC1 via `./run_hpc.sh`
(`gunicorn --workers 1 --threads 8 --worker-class gthread app:app`).
Keep `--workers 1`: `_chat_slots` and `_rate_log` live in process memory.
"""

import collections
import contextlib
from datetime import timedelta
import difflib
from email.message import EmailMessage
from functools import wraps
import hashlib
import html
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import smtplib
import sqlite3
import ssl
import tempfile
import threading
import time
from urllib.parse import quote as url_quote

import bcrypt
from flask import (
    Blueprint, Flask, Response, g, has_request_context, jsonify,
    redirect, request, send_from_directory, session, stream_with_context, url_for,
)
from flask.logging import default_handler
import requests
from werkzeug.exceptions import HTTPException
from werkzeug.middleware.proxy_fix import ProxyFix

from rag import (
    MAX_CHUNK_CHARS, SAFETY_FILE, build_context, estimate_tokens,
    has_unknown_words, is_missing_info, is_no_answer, long_sections,
    missing_safety_sections, refresh_knowledge, safety_reply, unethical_reply,
)

OLLAMA_HOST = os.environ.get('CSUBOT_OLLAMA', 'http://127.0.0.1:11434').rstrip('/')
DEFAULT_MODEL = os.environ.get('CSUBOT_MODEL', 'qwen3.5:9b')
RATE_LIMIT = 200
SIGNUP_LIMIT = 10
FORGOT_LIMIT = 5
RESET_SECONDS = 900
RESET_COOLDOWN = 120
RATE_WINDOW = 3600
# Each API key may send this many /chat requests in this many seconds.
API_RATE_LIMIT = int(os.environ.get('CSUBOT_API_RATE_LIMIT', '60'))
API_RATE_WINDOW = int(os.environ.get('CSUBOT_API_RATE_WINDOW', '3600'))
API_KEY_PREFIX = 'csubot_'
ALLOWED_ROLES = {'user', 'assistant'}
ACCOUNT_ROLES = {'student', 'staff', 'admin'}
SIGNUP_ROLES = {'student', 'staff'}
MAX_PASSWORD_BYTES = 72     # bcrypt truncates past 72 UTF-8 bytes
ADMIN_LIST_ROWS = 500
MAX_MSG_LEN = 2000
MAX_MESSAGES = 100
NUM_CTX = int(os.environ.get('CSUBOT_NUM_CTX', '2048'))
ANSWER_TOKENS = 450         # context tokens reserved for the reply
MAX_ANSWER_TOKENS = int(os.environ.get('CSUBOT_MAX_ANSWER_TOKENS', '700'))
# The chat page sends CSUBot's own answers back as history, and an answer can
# be longer than MAX_MSG_LEN, so assistant messages get their own larger limit.
MAX_REPLY_LEN = max(16000, MAX_ANSWER_TOKENS * 16)
MAX_BODY_BYTES = 1024 * 1024
LOG_UNANSWERED = os.environ.get('CSUBOT_LOG_UNANSWERED', '1') != '0'
LLM_SCRUB = os.environ.get('CSUBOT_LLM_SCRUB', '1') != '0'
LLM_SPELL_FIX = os.environ.get('CSUBOT_SPELL_FIX', '1') != '0'
SPELL_FIX_MAX_CHARS = 400   # longer messages are answered as typed
_REAL_REQUESTS_POST = requests.post

UNANSWERED_KEPT = 500
FEEDBACK_KEPT = 2000
STAFF_AUDIT_KEPT = 1000
STAFF_AUDIT_ROWS = 100
ANALYTICS_DAYS_KEPT = 90
ACTIVE_DAYS_KEPT = 30
STAFF_LIST_ROWS = 50
CHAT_SLOTS = int(os.environ.get('CSUBOT_CHAT_SLOTS', '5'))

ROOT = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get('CSUBOT_DB') or os.path.join(ROOT, 'csubot.db')
DB_BACKUP_DIR = os.path.join(os.path.dirname(os.path.abspath(DB_PATH)), 'backups')
DB_BACKUPS_KEPT = 14
KNOWLEDGE_DIR = os.path.join(ROOT, 'knowledge')
HISTORY_DIR = os.path.join(ROOT, 'knowledge_history')
HISTORY_KEPT = 30
KNOWLEDGE_FILES = (
    'about.md', 'library.md', 'dining.md', 'calendar.md', 'campus.md',
    'grades.md', 'admissions.md', 'registration.md', 'financial-aid.md',
    'advising.md', 'student-services.md', 'technology.md',
    'graduation-careers.md',
    SAFETY_FILE,
)

SECRET_KEY = os.environ.get('CSUBOT_SECRET', 'CHANGE_THIS_IN_PRODUCTION')
APP_PREFIX = os.environ.get('CSUBOT_PREFIX', '').rstrip('/')
IS_PRODUCTION = bool(APP_PREFIX)
BIND_HOST = os.environ.get('CSUBOT_BIND', '0.0.0.0')
BIND_PORT = int(os.environ.get('CSUBOT_PORT', '5001'))
SESSION_HOURS = 8
MAX_FAILED_LOGIN = 5        # per email + IP
MAX_FAILED_IP = 20          # per IP across emails
MAX_FAILED_EMAIL = 50       # per email across IPs
LOCKOUT_SECONDS = 900

TRUSTED_PROXIES = frozenset(
    p.strip() for p in os.environ.get(
        'CSUBOT_TRUSTED_PROXIES', '127.0.0.1,::1,136.168.201.110'
    ).split(',') if p.strip()
)


def parse_signup_domains(value):
    """Email domains from a comma-separated setting, lower-cased. Empty means no limit."""
    domains = (d.strip().lstrip('@').lower() for d in (value or '').split(','))
    return frozenset(d for d in domains if d)


# Email domains that may request an account at /signup. Empty: any domain.
# Accounts that already exist and accounts made with add_user.py are not checked.
SIGNUP_DOMAINS = parse_signup_domains(os.environ.get('CSUBOT_SIGNUP_DOMAINS', ''))

app = Flask(__name__)
app.secret_key = SECRET_KEY

if IS_PRODUCTION and SECRET_KEY == 'CHANGE_THIS_IN_PRODUCTION':
    raise RuntimeError('Set CSUBOT_SECRET before running in production.')

bp = Blueprint('main', __name__)
app.permanent_session_lifetime = timedelta(hours=SESSION_HOURS)
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SECURE=IS_PRODUCTION,
    SESSION_COOKIE_SAMESITE='Lax',
    SESSION_COOKIE_NAME='csubot_session',
    SESSION_COOKIE_PATH=APP_PREFIX or '/',
    APPLICATION_ROOT=APP_PREFIX or '/',
    PREFERRED_URL_SCHEME='https' if IS_PRODUCTION else 'http',
    MAX_CONTENT_LENGTH=MAX_BODY_BYTES,
)

# x_for=0 keeps request.remote_addr as the real TCP peer so client_ip() can
# walk X-Forwarded-For from right to left across trusted proxies only.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=0, x_proto=1, x_host=1)

REQUEST_ID_RE = re.compile(r'[A-Za-z0-9._-]{8,64}')


def request_id():
    """One identifier per request: the X-Request-ID header, error bodies and log lines."""
    rid = request.environ.get('csubot.request_id')
    if not rid:
        sent = request.headers.get('X-Request-ID', '')
        # Keep the identifier Odin or NGINX already gave this request, so one
        # value follows it across servers. Anything else gets a new one.
        if (request.remote_addr or '') in TRUSTED_PROXIES and REQUEST_ID_RE.fullmatch(sent):
            rid = sent
        else:
            rid = secrets.token_hex(8)
        request.environ['csubot.request_id'] = rid
    return rid


class _RequestIdLogFilter(logging.Filter):
    def filter(self, record):
        record.request_id = request_id() if has_request_context() else '-'
        return True


default_handler.addFilter(_RequestIdLogFilter())
default_handler.setFormatter(logging.Formatter(
    '[%(asctime)s] %(levelname)s [%(request_id)s] in %(module)s: %(message)s'))

_ERROR_CODES = {
    400: 'invalid_request', 401: 'unauthorized', 403: 'forbidden', 404: 'not_found',
    405: 'method_not_allowed', 413: 'payload_too_large', 429: 'rate_limited',
    500: 'internal_error', 502: 'upstream_error', 503: 'busy', 504: 'upstream_timeout',
}


def error_body(status, message, code=None):
    """The one shape every JSON error takes. `error` stays a string for csubot.js."""
    return {
        'error': message,
        'code': code or _ERROR_CODES.get(status, 'error'),
        'status': status,
        'request_id': request_id(),
    }


def api_error(status, message, code=None):
    return jsonify(error_body(status, message, code)), status


def _is_api_request():
    # By path, not endpoint: a 405 on /chat has no endpoint yet.
    return request.is_json or request.path[len(APP_PREFIX):] in ('/chat', '/feedback', '/health')


@app.before_request
def assign_request_id():
    request_id()


@app.after_request
def send_request_id(res):
    res.headers['X-Request-ID'] = request_id()
    return res


@app.errorhandler(HTTPException)
def http_error(e):
    """Errors raised by Flask itself (404, 405, 413, 500): JSON for API calls, the usual page otherwise."""
    if not _is_api_request():
        return e
    return api_error(e.code, e.description)


@contextlib.contextmanager
def get_db():
    """Commit or roll back on exit and close the SQLite handle."""
    db = sqlite3.connect(DB_PATH, timeout=5.0)
    db.row_factory = sqlite3.Row
    db.execute('PRAGMA busy_timeout = 5000')
    try:
        with db:
            yield db
    finally:
        db.close()


def _ensure_column(db, table, name, spec):
    cols = [row[1] for row in db.execute(f'PRAGMA table_info({table})')]
    if name not in cols:
        db.execute(f'ALTER TABLE {table} ADD COLUMN {name} {spec}')


def _chmod_owner_only(path):
    for suffix in ('', '-wal', '-shm'):
        target = path + suffix
        if os.path.exists(target):
            try:
                os.chmod(target, 0o600)
            except OSError as e:
                app.logger.warning('Could not make %s owner-only: %s', target, e)


def init_db():
    with get_db() as db:
        db.execute('PRAGMA journal_mode = WAL')
        db.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                email         TEXT    NOT NULL UNIQUE,
                password_hash TEXT    NOT NULL,
                created_at    INTEGER NOT NULL DEFAULT (strftime('%s','now'))
            );

            CREATE TABLE IF NOT EXISTS login_attempts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                email        TEXT    NOT NULL,
                ip           TEXT    NOT NULL,
                success      INTEGER NOT NULL DEFAULT 0,
                attempted_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
            );

            CREATE INDEX IF NOT EXISTS idx_login_attempts_email_time
                ON login_attempts (email, attempted_at);
            CREATE INDEX IF NOT EXISTS idx_login_attempts_time
                ON login_attempts (attempted_at);
            CREATE INDEX IF NOT EXISTS idx_login_attempts_ip_time
                ON login_attempts (ip, attempted_at);

            CREATE TABLE IF NOT EXISTS faqs (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                question   TEXT    NOT NULL,
                answer     TEXT    NOT NULL,
                updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
            );

            CREATE TABLE IF NOT EXISTS unanswered (
                id        INTEGER PRIMARY KEY AUTOINCREMENT,
                key       TEXT    NOT NULL UNIQUE,
                question  TEXT    NOT NULL,
                times     INTEGER NOT NULL DEFAULT 1,
                first_day TEXT    NOT NULL,
                last_day  TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS feedback (
                id       INTEGER PRIMARY KEY AUTOINCREMENT,
                helpful  INTEGER NOT NULL,
                question TEXT    NOT NULL,
                answer   TEXT    NOT NULL,
                day      TEXT    NOT NULL
            );

            CREATE TABLE IF NOT EXISTS staff_audit (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                created_at   INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                actor_id     INTEGER,
                actor_email  TEXT    NOT NULL,
                ip           TEXT    NOT NULL DEFAULT '',
                action       TEXT    NOT NULL,
                target       TEXT    NOT NULL,
                summary      TEXT    NOT NULL DEFAULT '',
                diff_text    TEXT    NOT NULL DEFAULT '',
                restore_data TEXT    NOT NULL DEFAULT '',
                reverted     INTEGER NOT NULL DEFAULT 0
            );

            CREATE INDEX IF NOT EXISTS idx_staff_audit_actor
                ON staff_audit (actor_email, id DESC);

            CREATE TABLE IF NOT EXISTS password_resets (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id      INTEGER NOT NULL UNIQUE,
                token_hash   TEXT    NOT NULL DEFAULT '',
                expires_at   INTEGER NOT NULL DEFAULT 0,
                delivery     TEXT    NOT NULL DEFAULT 'admin',
                requested_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                ip           TEXT    NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS analytics_daily (
                day         TEXT    PRIMARY KEY,
                questions   INTEGER NOT NULL DEFAULT 0,
                answered    INTEGER NOT NULL DEFAULT 0,
                unanswered  INTEGER NOT NULL DEFAULT 0,
                busy_hits   INTEGER NOT NULL DEFAULT 0,
                latency_ms  INTEGER NOT NULL DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS analytics_topics (
                day    TEXT    NOT NULL,
                topic  TEXT    NOT NULL,
                asks   INTEGER NOT NULL DEFAULT 0,
                PRIMARY KEY (day, topic)
            );

            CREATE TABLE IF NOT EXISTS analytics_active (
                day        TEXT    NOT NULL,
                anon_token TEXT    NOT NULL,
                is_student INTEGER NOT NULL DEFAULT 1,
                PRIMARY KEY (day, anon_token)
            );

            -- Only the SHA-256 of each key is kept; the key itself is shown once and never stored.
            CREATE TABLE IF NOT EXISTS api_keys (
                id         INTEGER PRIMARY KEY AUTOINCREMENT,
                key_hash   TEXT    NOT NULL UNIQUE,
                label      TEXT    NOT NULL,
                created_by TEXT    NOT NULL DEFAULT '',
                created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
                revoked_at INTEGER
            );

            -- Rate-limit history that every Gunicorn worker shares.
            CREATE TABLE IF NOT EXISTS rate_events (
                bucket TEXT NOT NULL,
                at     REAL NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_rate_events ON rate_events (bucket, at);
        """)
        # Existing rows may contain first-pass text. Only display text produced by the rewrite pipeline.
        for table in ('feedback', 'unanswered'):
            _ensure_column(db, table, 'topic_rewritten', 'INTEGER NOT NULL DEFAULT 0')
        _ensure_column(db, 'users', 'role', "TEXT NOT NULL DEFAULT 'student'")
        _ensure_column(db, 'users', 'status', "TEXT NOT NULL DEFAULT 'approved'")
        _ensure_column(db, 'users', 'must_change_password', 'INTEGER NOT NULL DEFAULT 0')
    _chmod_owner_only(DB_PATH)


init_db()

_backup_lock = threading.Lock()


def backup_db():
    """Write a daily owner-only SQLite backup (keeping the newest DB_BACKUPS_KEPT)."""
    with _backup_lock:
        target = os.path.join(DB_BACKUP_DIR, time.strftime('csubot-%Y%m%d.db'))
        if os.path.exists(target):
            return None
        try:
            os.makedirs(DB_BACKUP_DIR, mode=0o700, exist_ok=True)
            partial = target + '.part'
            src = sqlite3.connect(DB_PATH, timeout=5.0)
            dst = sqlite3.connect(partial)
            try:
                src.backup(dst)
            finally:
                dst.close()
                src.close()
            os.chmod(partial, 0o600)
            os.replace(partial, target)
            old = sorted(
                n for n in os.listdir(DB_BACKUP_DIR)
                if re.fullmatch(r'csubot-\d{8}\.db', n)
            )[:-DB_BACKUPS_KEPT]
            for name in old:
                os.remove(os.path.join(DB_BACKUP_DIR, name))
            return target
        except (OSError, sqlite3.Error) as e:
            app.logger.warning('Database backup failed: %s', e)
            return None


backup_db()


def csrf_token():
    token = session.get('csrf')
    if not token:
        token = secrets.token_hex(32)
        session['csrf'] = token
    return token


def csrf_field():
    return f'<input type="hidden" name="csrf_token" value="{csrf_token()}"/>'


def csp_nonce():
    nonce = getattr(g, 'csp_nonce', None)
    if not nonce:
        nonce = secrets.token_hex(16)
        g.csp_nonce = nonce
    return nonce


def read_html(name):
    with open(os.path.join(ROOT, name), encoding='utf-8') as f:
        page = f.read().replace('__PREFIX__', APP_PREFIX)
    if '__CHAT_SESSION__' in page:
        scope = ''
        if current_user():
            scope = hashlib.sha256(csrf_token().encode('ascii')).hexdigest()
        page = page.replace('__CHAT_SESSION__', scope)
    if '__CSRF__' in page:
        page = page.replace('__CSRF__', csrf_token())
    if '__NONCE__' in page:
        page = page.replace('__NONCE__', csp_nonce())
    return page


def _form_int(name):
    try:
        return int(request.form.get(name, '0'))
    except ValueError:
        return 0


def _post_btn(path, token, fields, label, cls, aria=None):
    inputs = ''.join(
        f'<input type="hidden" name="{k}" value="{html.escape(str(v), quote=True)}"/>'
        for k, v in fields.items()
    )
    aria_attr = f' aria-label="{html.escape(aria, quote=True)}"' if aria else ''
    return (
        f'<form method="POST" action="{APP_PREFIX}{path}">'
        f'{token}{inputs}'
        f'<button class="{cls}" type="submit"{aria_attr}>{html.escape(label)}</button></form>'
    )


def _hash_password(password):
    return bcrypt.hashpw(password.encode('utf-8'), bcrypt.gensalt(rounds=12)).decode()


def validate_password(password):
    if len(password) < 8:
        return 'Password must be at least 8 characters.'
    if '\x00' in password:
        return 'Password contains an invalid character.'
    if len(password.encode('utf-8')) > MAX_PASSWORD_BYTES:
        return f'Password must be {MAX_PASSWORD_BYTES} bytes or fewer.'
    return None


def _pw_tag(password_hash):
    """HMAC of password_hash stored in session so changing a password revokes cookies."""
    return hmac.new(SECRET_KEY.encode('utf-8'), password_hash.encode('utf-8'), 'sha256').hexdigest()[:16]


def _flash_class(flash):
    if flash and ('Warning:' in flash or flash.startswith(('Invalid', 'Not saved', 'That version'))):
        return 'flash flash-warn'
    return 'flash'


def client_ip():
    """Walk X-Forwarded-For right-to-left from the TCP peer, skipping trusted proxies."""
    peer = request.remote_addr or ''
    chain = [p.strip() for p in request.headers.get('X-Forwarded-For', '').split(',') if p.strip()]
    chain.append(peer)
    for addr in reversed(chain):
        try:
            addr = str(ipaddress.ip_address(addr))
        except ValueError:
            break
        if addr not in TRUSTED_PROXIES:
            return addr
    return peer


def show_box(html_text, placeholder, message, open_style='display:block;'):
    if not message:
        return html_text
    return html_text.replace(
        f'style="display:none;">{placeholder}',
        f'style="{open_style}">{html.escape(message)}',
    )


def get_user_by_email(email):
    with get_db() as db:
        return db.execute('SELECT * FROM users WHERE LOWER(email) = ?', (email.lower(),)).fetchone()


def get_user_by_id(user_id):
    with get_db() as db:
        return db.execute('SELECT * FROM users WHERE id = ?', (user_id,)).fetchone()


def current_user():
    uid = session.get('user_id')
    if not uid:
        return None
    user = get_user_by_id(uid)
    if not user or not hmac.compare_digest(session.get('pw_tag', ''), _pw_tag(user['password_hash'])):
        return None
    return user


def redirect_for_user(user):
    if not user or user['status'] != 'approved':
        return redirect(url_for('main.pending_page'))
    if user['must_change_password']:
        return redirect(url_for('main.change_password_page'))
    if user['role'] == 'admin':
        return redirect(url_for('main.admin_page'))
    if user['role'] == 'staff':
        return redirect(url_for('main.staff_page'))
    return redirect(url_for('main.index'))


def record_attempt(email, ip, success):
    cutoff = int(time.time()) - LOCKOUT_SECONDS
    with get_db() as db:
        db.execute('DELETE FROM login_attempts WHERE attempted_at <= ?', (cutoff,))
        db.execute(
            'INSERT INTO login_attempts (email, ip, success) VALUES (?, ?, ?)',
            (email.lower(), ip, 1 if success else 0),
        )


def recent_failures(email, ip):
    cutoff = int(time.time()) - LOCKOUT_SECONDS
    email = email.lower()
    with get_db() as db:
        return db.execute("""
            SELECT COALESCE(SUM(LOWER(email) = ? AND ip = ?), 0),
                   COALESCE(SUM(ip = ?), 0),
                   COALESCE(SUM(LOWER(email) = ?), 0)
            FROM login_attempts INDEXED BY idx_login_attempts_time
            WHERE attempted_at > ?
              AND success = 0
              AND (LOWER(email) = ? OR ip = ?)
        """, (email, ip, ip, email, cutoff, email, ip)).fetchone()


def is_locked_out(email, ip):
    pair, by_ip, by_email = recent_failures(email, ip)
    return pair >= MAX_FAILED_LOGIN or by_ip >= MAX_FAILED_IP or by_email >= MAX_FAILED_EMAIL


def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'user_id' not in session:
            if request.is_json or request.method == 'POST':
                return api_error(401, 'Unauthorized. Please log in.')
            return redirect(url_for('main.login_page'))
        return f(*args, **kwargs)
    return decorated


def approved_required(*roles):
    def decorator(f):
        @wraps(f)
        @login_required
        def decorated(*args, **kwargs):
            user = current_user()
            if not user:
                session.clear()
                if _is_api_request():
                    return api_error(401, 'Unauthorized. Please log in.')
                return redirect(url_for('main.login_page'))
            if user['status'] != 'approved':
                if _is_api_request():
                    errs = {
                        'banned': 'This account has been banned.',
                        'denied': 'This account was not approved.',
                    }
                    return api_error(403, errs.get(user['status'], 'Account pending approval.'),
                                     'account_not_approved')
                return redirect(url_for('main.pending_page'))
            if user['must_change_password']:
                if _is_api_request():
                    return api_error(403, 'Please choose a new password before continuing.',
                                     'password_change_required')
                return redirect(url_for('main.change_password_page'))
            if roles and user['role'] not in roles:
                if _is_api_request():
                    return api_error(403, 'Forbidden.')
                return redirect_for_user(user)
            return f(*args, **kwargs)
        return decorated
    return decorator


def bearer_key():
    """The key in `Authorization: Bearer <key>`, or None. The URL and the body are never read."""
    scheme, _, value = request.headers.get('Authorization', '').partition(' ')
    value = value.strip()
    return value if scheme.lower() == 'bearer' and value else None


def _hash_api_key(key):
    # A key is 256 random bits, so one SHA-256 is enough: there is nothing to guess.
    return _hash_reset_token(key)


def current_api_key():
    """The row of the unrevoked API key this request presented, or None. Looked up once per request."""
    if 'csubot.api_key' not in request.environ:
        key, row = bearer_key(), None
        if key and key.startswith(API_KEY_PREFIX) and len(key) <= 200:
            with get_db() as db:
                row = db.execute(
                    'SELECT id, label FROM api_keys WHERE key_hash = ? AND revoked_at IS NULL',
                    (_hash_api_key(key),),
                ).fetchone()
        request.environ['csubot.api_key'] = row
    return request.environ['csubot.api_key']


def api_key_or_session(f):
    """A valid API key in the Authorization header, or else the checks every signed-in route has."""
    with_session = approved_required('student', 'staff', 'admin')(f)

    @wraps(f)
    def decorated(*args, **kwargs):
        if current_api_key():
            return f(*args, **kwargs)
        if bearer_key() and 'user_id' not in session:
            return api_error(401, 'Invalid or revoked API key.', 'invalid_api_key')
        return with_session(*args, **kwargs)
    return decorated


_NAV_ICONS = {
    'users': '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H6a4 4 0 0 0-4 4v2"/><circle cx="9" cy="7" r="4"/><path d="M22 21v-2a4 4 0 0 0-3-3.87"/><path d="M16 3.13a4 4 0 0 1 0 7.75"/></svg>',
    'book': '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M2 3h6a4 4 0 0 1 4 4v14a3 3 0 0 0-3-3H2z"/><path d="M22 3h-6a4 4 0 0 0-4 4v14a3 3 0 0 1 3-3h7z"/></svg>',
    'chart': '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><line x1="18" y1="20" x2="18" y2="10"/><line x1="12" y1="20" x2="12" y2="4"/><line x1="6" y1="20" x2="6" y2="14"/></svg>',
    'chat': '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 15a2 2 0 0 1-2 2H7l-4 4V5a2 2 0 0 1 2-2h14a2 2 0 0 1 2 2z"/></svg>',
    'login': '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M15 3h4a2 2 0 0 1 2 2v14a2 2 0 0 1-2 2h-4"/><polyline points="10 17 15 12 10 7"/><line x1="15" y1="12" x2="3" y2="12"/></svg>',
    'user_plus': '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M16 21v-2a4 4 0 0 0-4-4H5a4 4 0 0 0-4 4v2"/><circle cx="8.5" cy="7" r="4"/><line x1="20" y1="8" x2="20" y2="14"/><line x1="23" y1="11" x2="17" y2="11"/></svg>',
}


def _nav_link(path, icon_key, label):
    return f'<a class="config-btn" href="{APP_PREFIX}{path}">{_NAV_ICONS[icon_key]}{label}</a>'


def role_nav(user):
    links = []
    if user['role'] == 'admin':
        links.append(_nav_link('/admin', 'users', 'Approve users'))
    if user['role'] in ('staff', 'admin'):
        links.append(_nav_link('/staff', 'book', 'Knowledge'))
        links.append(_nav_link('/analytics', 'chart', 'Analytics'))
    return ''.join(links)


_rate_lock = threading.Lock()
_rate_log = {}


def _shared_rate_limited(key, limit, window):
    """The sliding window below, kept in SQLite so every Gunicorn worker counts together."""
    bucket = ':'.join(str(part) for part in key)
    now = time.time()
    with get_db() as db:
        # Take the write lock first, so two workers cannot both count before either records.
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM rate_events WHERE bucket = ? AND at <= ?', (bucket, now - window))
        used = db.execute('SELECT COUNT(*) FROM rate_events WHERE bucket = ?', (bucket,)).fetchone()[0]
        if used >= limit:
            return True
        db.execute('INSERT INTO rate_events (bucket, at) VALUES (?, ?)', (bucket, now))
        return False


def is_rate_limited(key, limit=None, window=RATE_WINDOW, shared=False):
    limit = RATE_LIMIT if limit is None else limit
    if shared:
        return _shared_rate_limited(key, limit, window)
    now = time.time()
    with _rate_lock:
        log = _rate_log.setdefault(key, collections.deque())
        while log and now - log[0] >= window:
            log.popleft()
        if len(log) >= limit:
            return True
        log.append(now)
        if len(_rate_log) > 5000:
            for k in [k for k, v in _rate_log.items() if not v or now - v[-1] >= window]:
                del _rate_log[k]
        return False


EMAIL_RE = re.compile(r'[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}')
PHONE_RE = re.compile(r'\(?\d{3}\)?[-.\s]\d{3}[-.\s]\d{4}')
LONG_NUMBER_RE = re.compile(r'\d{5,}')

_NON_NAME_HANDLES = frozenset({
    'student', 'students', 'staff', 'admin', 'administrator', 'user', 'users',
    'test', 'testing', 'demo', 'guest', 'info', 'help', 'office', 'support',
    'csub', 'csubot', 'runner', 'runners', 'roadrunner', 'bakersfield',
    'admissions', 'registrar', 'library', 'advising', 'housing', 'parking',
    'finaid', 'tutoring', 'counseling', 'science', 'campus', 'service',
})

_NON_NAME_AFTER_IAM = frozenset({
    'a', 'an', 'the', 'in', 'on', 'at', 'from', 'with', 'for', 'to', 'of', 'by',
    'not', 'so', 'very', 'really', 'just', 'still', 'already', 'also', 'only',
    'currently', 'about', 'going', 'trying', 'looking', 'asking', 'wondering',
    'taking', 'enrolled', 'registered', 'applying', 'graduating', 'transferring',
    'failing', 'struggling', 'missing', 'waiting', 'working', 'living', 'visiting',
    'paying', 'having', 'getting', 'doing', 'feeling', 'being', 'calling',
    'unable', 'able', 'eligible', 'ineligible', 'new', 'here', 'lost', 'late',
    'sick', 'broke', 'hungry', 'stuck', 'confused', 'worried', 'stressed',
    'anxious', 'upset', 'mad', 'scared', 'tired', 'happy', 'glad', 'sorry',
    'freshman', 'sophomore', 'junior', 'senior', 'undergrad', 'undergraduate',
    'graduate', 'student', 'transfer', 'international', 'resident', 'nonresident',
    'veteran', 'staff', 'faculty', 'online', 'part', 'full', 'out', 'back',
    'done', 'ready', 'sure', 'unsure', 'curious', 'interested',
})

_CONNECTOR_WORDS = frozenset({
    'is', 'was', 'are', 'were', 'has', 'had', 'have', 'will', 'would', 'can',
    'could', 'should', 'did', 'does', 'do', 'got', 'took', 'said', 'told',
    'asked', 'gave', 'wants', 'needs', 'lost', 'failed', 'dropped', 'missed',
    'and', 'or', 'but', 'who', 'that', 'whom', 'whose', 'in', 'on', 'at',
    'from', 'with', 'to', 'for', 'of', 'about', 'office', 'hours',
    'email', 'phone', 'class', 'course', 'grade', 'syllabus',
})

_NON_NAMES = _CONNECTOR_WORDS | _NON_NAME_AFTER_IAM | _NON_NAME_HANDLES

_COMMON_FIRST_NAMES_RE = re.compile(
    r'\b('
    r'aaron|abdul|abdullah|abigail|adam|adrian|adriana|ahmed|aiden|aisha|alan|'
    r'albert|alberto|alejandra|alejandro|alex|alexa|alexander|alexandra|alexis|'
    r'alfredo|ali|alice|alicia|allison|alyssa|amanda|amber|amelia|amina|amir|'
    r'amy|ana|andrea|andres|andrew|angel|angela|angelica|anna|anthony|antonio|'
    r'aria|ariana|armando|arthur|ashley|austin|ava|ayesha|'
    r'beatriz|benjamin|betty|bianca|blake|brandon|brenda|brian|brianna|brittany|'
    r'brooke|bryan|caleb|cameron|camila|carlos|carmen|carolina|caroline|'
    r'catherine|cesar|charles|charlotte|chloe|chris|christina|christine|'
    r'christopher|cindy|claire|claudia|cody|colin|connor|courtney|cristian|'
    r'crystal|cynthia|daisy|damian|dan|dana|daniel|daniela|danny|derek|diana|'
    r'diego|dominic|donald|donna|dylan|'
    r'edgar|eduardo|edward|elena|eli|elijah|elizabeth|ella|emily|emma|emmanuel|'
    r'enrique|eric|erica|erik|erika|erin|ernesto|esmeralda|ethan|eva|evan|evelyn|'
    r'fabian|fatima|felipe|fernanda|fernando|francisco|frank|'
    r'gabriel|gabriela|gabrielle|gary|genesis|george|gerardo|gianna|gilbert|'
    r'gloria|greg|gregory|guadalupe|gustavo|'
    r'hailey|hamza|hannah|harper|hassan|heather|hector|helen|henry|holly|'
    r'hugo|hussein|ian|ibrahim|isaac|isabel|isabella|isaiah|ivan|'
    r'jack|jackson|jacob|jacqueline|jade|jaime|jake|jalal|jamal|james|jamie|'
    r'jane|janet|jared|jasmine|jason|javier|jayden|jeff|jeffrey|jenna|jennifer|'
    r'jeremy|jerry|jesse|jessica|jesus|jill|jim|jimmy|joan|joanna|jocelyn|joe|'
    r'joel|john|johnny|jon|jonathan|jordan|jorge|jose|joseph|josh|joshua|josue|'
    r'juan|judith|julia|julian|julie|justin|'
    r'kaitlyn|karen|karina|kate|katherine|kathleen|kathryn|katie|kayla|keith|'
    r'kelly|kenneth|kevin|khalid|kim|kimberly|kyle|'
    r'larry|laura|lauren|layla|leah|leo|leonardo|leslie|liam|liliana|lily|'
    r'linda|lindsay|lisa|logan|lorena|lori|louis|lucas|lucia|luis|luke|'
    r'madeline|madison|makayla|manuel|marc|marco|marcos|marcus|margaret|maria|'
    r'mariah|mariana|marie|mario|marisol|marissa|martha|mary|mateo|matthew|'
    r'maya|megan|melanie|melissa|mia|michael|michelle|miguel|mike|miranda|'
    r'mohamed|mohammad|mohammed|molly|monica|morgan|muhammad|mustafa|'
    r'nadia|nancy|naomi|natalia|natalie|nathan|nathaniel|nicholas|nick|nicole|'
    r'noah|nolan|nora|norma|oliver|olivia|omar|oscar|owen|'
    r'pamela|paola|patricia|patrick|paul|paula|pedro|peter|philip|priscilla|'
    r'rachel|rafael|ramon|randy|raquel|raul|raymond|rebecca|ricardo|richard|'
    r'rick|robert|roberto|rocio|rodolfo|roger|ronald|rosa|ruben|russell|ruth|ryan|'
    r'sabrina|salma|sam|samantha|samuel|sandra|santiago|sara|sarah|savannah|'
    r'scott|sean|sebastian|sergio|shane|shannon|sharon|shaun|shawn|sierra|'
    r'silvia|sofia|sonia|sophia|sophie|stacy|stephanie|stephen|steve|steven|'
    r'susan|sydney|sylvia|tania|tara|tariq|taylor|teresa|thomas|tiffany|'
    r'tim|timothy|todd|tom|tony|travis|trevor|tristan|tyler|'
    r'valeria|valerie|vanessa|veronica|victor|victoria|vincent|virginia|'
    r'wendy|wesley|william|wyatt|xavier|yasmin|yesenia|yolanda|yusuf|'
    r'zachary|zainab|zoe|zoey'
    r')\b',
    re.IGNORECASE,
)

_EXPLICIT_INTRO_RE = re.compile(
    r'\b(my name is|me llamo|mi nombre es|call me)\s+([A-Za-z]{2,20})(?:\s+([A-Z][a-z]{1,20}))?\b',
    re.IGNORECASE,
)
_IAM_NAME_RE = re.compile(r"\b(i am|i'm|im)\s+([A-Za-z]{2,20})\b", re.IGNORECASE)
_RELATION_NAME_RE = re.compile(
    r'\b(my|our|a|mi|un|una)\s+'
    r'(friend|roommate|classmate|partner|boyfriend|girlfriend|husband|wife|spouse|'
    r'brother|sister|son|daughter|child|kid|cousin|amigo|amiga|companero|companera|'
    r'hermano|hermana|novio|novia)\s+([A-Za-z]{2,20})\b',
    re.IGNORECASE,
)
_TITLE_NAME_RE = re.compile(
    r'\b(professor|prof|dr|mr|mrs|ms|mx|instructor|teacher)\.?[ \t]+([A-Za-z]{2,20})\b',
    re.IGNORECASE,
)
_SIGNOFF_NAME_RE = re.compile(
    r'(?:,\s*|\b(?:thanks|thank you|sincerely|regards|gracias),?\s+)([A-Za-z]{2,20})\s*[.!]?\s*$',
    re.IGNORECASE,
)


def scrub(text, limit, account_email=None):
    """Strip emails, phones, 5+ digit IDs, account handles, and personal names."""
    if account_email is None and has_request_context():
        account_email = session.get('email', '')

    text = EMAIL_RE.sub('[email]', text or '')
    text = PHONE_RE.sub('[phone]', text)
    text = LONG_NUMBER_RE.sub('[number]', text)

    if account_email and '@' in account_email:
        local = account_email.split('@', 1)[0].lower()
        for part in re.findall(r'[a-z]{3,}', local):
            if part not in _NON_NAME_HANDLES:
                text = re.sub(rf'\b{re.escape(part)}\b', '[name]', text, flags=re.IGNORECASE)

    text = _EXPLICIT_INTRO_RE.sub(
        lambda m: m.group(0) if m.group(2).lower() in _NON_NAMES else f'{m.group(1)} [name]',
        text,
    )
    text = _IAM_NAME_RE.sub(
        lambda m: m.group(0) if m.group(2).lower() in (_NON_NAME_AFTER_IAM | _NON_NAME_HANDLES) else f'{m.group(1)} [name]',
        text,
    )
    text = _RELATION_NAME_RE.sub(
        lambda m: m.group(0) if m.group(3).lower() in _NON_NAMES else f'{m.group(1)} {m.group(2)} [name]',
        text,
    )
    text = _TITLE_NAME_RE.sub(
        lambda m: m.group(0) if m.group(2).lower() in _NON_NAMES else f'{m.group(1)} [name]',
        text,
    )
    text = _SIGNOFF_NAME_RE.sub(
        lambda m: m.group(0) if m.group(1).lower() in _NON_NAMES else m.group(0)[:m.start(1) - m.start(0)] + '[name]',
        text,
    )

    text = _COMMON_FIRST_NAMES_RE.sub('[name]', text)
    text = re.sub(r'(?:\[name\]\s+)+\[name\]', '[name]', text)
    return ' '.join(text.split())[:limit]


def today():
    return time.strftime('%Y-%m-%d')


def _day_offset(days_ago):
    return time.strftime('%Y-%m-%d', time.localtime(time.time() - days_ago * 86400))


_TOPIC_LABELS = {
    'about.md': 'About CSUB',
    'admissions.md': 'Admissions',
    'advising.md': 'Advising & Tutoring',
    'calendar.md': 'Academic Calendar',
    'campus.md': 'Campus & Parking',
    'dining.md': 'Campus Dining',
    'financial-aid.md': 'Tuition & Financial Aid',
    'grades.md': 'Grades & Degree Rules',
    'graduation-careers.md': 'Graduation & Careers',
    'library.md': 'Stiern Library',
    'registration.md': 'Registration & Classes',
    'student-services.md': 'Student Services & Housing',
    'technology.md': 'IT, myCSUB & Canvas',
    'faq': 'Staff FAQs',
}


def _anon_active_token(user_id):
    msg = f'active:{int(user_id)}'.encode('utf-8')
    return hmac.new(SECRET_KEY.encode('utf-8'), msg, 'sha256').hexdigest()[:24]


def record_busy_hit():
    try:
        with get_db() as db:
            db.execute("""
                INSERT INTO analytics_daily (day, busy_hits) VALUES (?, 1)
                ON CONFLICT(day) DO UPDATE SET busy_hits = busy_hits + 1
            """, (today(),))
    except sqlite3.Error as e:
        app.logger.warning('Could not record busy analytics: %s', e)


def record_chat_analytics(user_id, is_student, answer, top_topic, elapsed_ms):
    day = today()
    said_no = is_no_answer(answer)
    ans_inc = 0 if said_no else 1
    unans_inc = 1 if said_no else 0
    # An API key is a program, not a person: its questions count, but not as an active user.
    anon = _anon_active_token(user_id) if user_id is not None else None
    cutoff_90 = _day_offset(ANALYTICS_DAYS_KEPT)
    cutoff_30 = _day_offset(ACTIVE_DAYS_KEPT)
    try:
        with get_db() as db:
            db.execute("""
                INSERT INTO analytics_daily (day, questions, answered, unanswered, latency_ms)
                VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(day) DO UPDATE SET
                    questions  = questions + 1,
                    answered   = answered + excluded.answered,
                    unanswered = unanswered + excluded.unanswered,
                    latency_ms = latency_ms + excluded.latency_ms
            """, (day, ans_inc, unans_inc, max(0, int(elapsed_ms))))
            if anon:
                db.execute("""
                    INSERT OR IGNORE INTO analytics_active (day, anon_token, is_student)
                    VALUES (?, ?, ?)
                """, (day, anon, 1 if is_student else 0))
            if ans_inc and top_topic:
                db.execute("""
                    INSERT INTO analytics_topics (day, topic, asks) VALUES (?, ?, 1)
                    ON CONFLICT(day, topic) DO UPDATE SET asks = asks + 1
                """, (day, top_topic))
            db.execute('DELETE FROM analytics_daily WHERE day < ?', (cutoff_90,))
            db.execute('DELETE FROM analytics_topics WHERE day < ?', (cutoff_90,))
            db.execute('DELETE FROM analytics_active WHERE day < ?', (cutoff_30,))
    except sqlite3.Error as e:
        app.logger.warning('Could not record chat analytics: %s', e)


def _ollama_complete(system_prompt, user_text, num_ctx=512, num_predict=50, timeout=12):
    """Run a short non-streaming Ollama completion; returns the first line or None."""
    try:
        res = requests.post(
            f'{OLLAMA_HOST}/api/chat',
            json={
                'model': DEFAULT_MODEL,
                'messages': [
                    {'role': 'system', 'content': system_prompt},
                    {'role': 'user', 'content': user_text},
                ],
                'stream': False,
                'think': False,
                'options': {'temperature': 0.0, 'num_ctx': num_ctx, 'num_predict': num_predict},
            },
            timeout=timeout,
        )
        res.raise_for_status()
        data = res.json()
        reply = ((data.get('message') or {}).get('content') or '').strip()
    except Exception:
        return None
    # A reply cut off at num_predict is incomplete, so it is not used.
    if not reply or data.get('done_reason') == 'length':
        return None
    return reply.splitlines()[0].strip().strip('"').strip("'") or None


_TOPIC_REWRITE_PROMPT = (
    'Rewrite the student message into ONE short, anonymous general university question '
    '(under 18 words) capturing ONLY the campus policy, office, or resource they are asking about. '
    'Remove all names, personal stories, first-person details, and placeholders like [name] or [number]. '
    'If the message has NO legitimate university question (for example gibberish, an essay/homework '
    'request, or a purely personal statement with no campus topic), reply with ONLY the word SKIP.'
)


def rewrite_question_as_topic(scrubbed_question, account_email=''):
    line = _ollama_complete(_TOPIC_REWRITE_PROMPT, scrubbed_question, timeout=15)
    if not line:
        return None
    if line.upper().rstrip('.') == 'SKIP' or is_no_answer(line) or not line.endswith('?'):
        return 'SKIP'
    cleaned = scrub(line, 300, account_email=account_email)
    return cleaned if len(cleaned) >= 8 else None


def _store_rewritten_topic(question, account_email, day, feedback_id=None, answer=''):
    topic = rewrite_question_as_topic(question, account_email=account_email)
    if not topic or topic == 'SKIP' or safety_reply(topic) or unethical_reply(topic):
        return
    key = ' '.join(re.findall(r'[a-z0-9]+', topic.lower()))
    if len(key) < 8:
        return
    with get_db() as db:
        if feedback_id is not None:
            db.execute(
                'UPDATE feedback SET question = ?, answer = ?, topic_rewritten = 1 WHERE id = ?',
                (topic, answer, feedback_id),
            )
        else:
            db.execute("""
                INSERT INTO unanswered (key, question, first_day, last_day, topic_rewritten)
                VALUES (?, ?, ?, ?, 1)
                ON CONFLICT(key) DO UPDATE SET times = times + 1,
                    first_day = MIN(first_day, excluded.first_day),
                    last_day = MAX(last_day, excluded.last_day),
                    question = excluded.question, topic_rewritten = 1
            """, (key, topic, day, day))
            db.execute(
                'DELETE FROM unanswered WHERE id NOT IN '
                '(SELECT id FROM unanswered ORDER BY last_day DESC, id DESC LIMIT ?)',
                (UNANSWERED_KEPT,),
            )


# Keep pending text only in memory and bound background work on the shared model.
_topic_slots = threading.BoundedSemaphore(2)


def _schedule_topic_rewrite(question, account_email, day, feedback_id=None, answer=''):
    if not LLM_SCRUB or not _topic_slots.acquire(blocking=False):
        return

    def work():
        try:
            _store_rewritten_topic(question, account_email, day, feedback_id, answer)
        except sqlite3.Error:
            app.logger.warning('Could not store anonymized feedback topic.')
        finally:
            _topic_slots.release()

    try:
        threading.Thread(target=work, daemon=True).start()
    except RuntimeError:
        _topic_slots.release()


def note_unanswered(question, answer):
    if not LOG_UNANSWERED or not is_missing_info(answer):
        return
    if safety_reply(question) or unethical_reply(question):
        return
    account_email = session.get('email', '') if has_request_context() else ''
    cleaned = scrub(question, 300, account_email=account_email)
    if cleaned and not safety_reply(cleaned) and not unethical_reply(cleaned):
        _schedule_topic_rewrite(cleaned, account_email, today())


@bp.before_request
def csrf_protect():
    if request.method != 'POST':
        return None
    # CSRF rides on the cookie a browser sends by itself. A valid API key is not sent that way.
    if request.endpoint == 'main.chat' and current_api_key():
        return None
    expected = session.get('csrf', '')
    sent = request.headers.get('X-CSRF-Token') or request.form.get('csrf_token', '')
    if expected and sent and hmac.compare_digest(expected, sent):
        return None

    retry = 'Your session expired. Please try again.'
    public_post_targets = {
        'main.login': 'main.login_page',
        'main.signup': 'main.signup_page',
        'main.forgot_password': 'main.forgot_password_page',
        'main.reset_password': 'main.forgot_password_page',
    }
    if request.endpoint in public_post_targets:
        return redirect(url_for(public_post_targets[request.endpoint], error=retry))
    if 'user_id' not in session:
        return None
    if _is_api_request():
        return api_error(403, 'Security check failed. Reload the page and try again.', 'csrf_failed')
    home = html.escape(url_for('main.index'))
    return (
        '<!DOCTYPE html><meta charset="utf-8"><title>CSUBot</title>'
        '<p>Security check failed, so nothing was changed. '
        f'<a href="{home}">Go back to CSUBot</a> and try again.</p>'
    ), 403


@bp.after_request
def security_headers(res):
    res.headers.setdefault('X-Content-Type-Options', 'nosniff')
    res.headers.setdefault('X-Frame-Options', 'DENY')
    res.headers.setdefault('Referrer-Policy', 'same-origin')
    if res.mimetype == 'text/html':
        res.headers['Cache-Control'] = 'no-store'
        res.headers.setdefault(
            'Content-Security-Policy',
            f"default-src 'self'; "
            f"script-src 'self' 'nonce-{csp_nonce()}'; "
            f"style-src 'self' 'unsafe-inline'; "
            f"font-src 'self'; "
            f"img-src 'self' data:; "
            f"connect-src 'self'; "
            f"frame-ancestors 'none'; "
            f"base-uri 'self'; "
            f"form-action 'self'",
        )
    return res


@bp.route('/login', methods=['GET'])
def login_page():
    user = current_user()
    if user:
        return redirect_for_user(user)
    page = read_html('login.html')
    page = show_box(page, '__ERROR__', request.args.get('error', ''))
    return show_box(page, '__NOTICE__', request.args.get('notice', ''))


@bp.route('/login', methods=['POST'])
def login():
    email = request.form.get('email', '').strip().lower()
    password = request.form.get('password', '')
    ip = client_ip()

    if not email or not password:
        return redirect(url_for('main.login_page', error='Email and password are required.'))
    if is_locked_out(email, ip):
        return redirect(url_for('main.login_page', error='Too many failed attempts. Try again in 15 minutes.'))

    user = get_user_by_email(email)
    # Always run bcrypt even when user is missing to avoid timing enumeration.
    dummy_hash = b'$2b$12$aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'
    stored_hash = user['password_hash'].encode() if user else dummy_hash

    password_ok = False
    try:
        if '\x00' in password or len(password.encode('utf-8')) > 1024:
            bcrypt.checkpw(b'invalid', dummy_hash)
        else:
            password_ok = bcrypt.checkpw(password.encode('utf-8'), stored_hash)
    except Exception:
        password_ok = False

    if not user or not password_ok:
        record_attempt(email, ip, success=False)
        remaining = max(0, MAX_FAILED_LOGIN - recent_failures(email, ip)[0])
        msg = 'Invalid credentials.'
        if remaining <= 2:
            msg += f' {remaining} attempt(s) remaining before lockout.'
        return redirect(url_for('main.login_page', error=msg))

    if user['status'] == 'denied':
        return redirect(url_for('main.login_page', error='This account was not approved. Contact an admin.'))
    if user['status'] == 'banned':
        return redirect(url_for('main.login_page', error='This account has been banned.'))

    record_attempt(email, ip, success=True)
    session.clear()
    session.permanent = True
    session['user_id'] = user['id']
    session['email'] = user['email']
    session['pw_tag'] = _pw_tag(user['password_hash'])
    csrf_token()  # Tabs opened after login share this sign-in scope.

    backup_db()
    return redirect_for_user(user)


@bp.route('/signup', methods=['GET'])
def signup_page():
    user = current_user()
    if user:
        return redirect_for_user(user)
    return show_box(read_html('signup.html'), '__ERROR__', request.args.get('error', ''))


def signup_domain_allowed(email):
    """Whether this address may sign up: always when SIGNUP_DOMAINS is empty,
    otherwise only when everything after its first @ is exactly a listed domain.
    A subdomain of a listed domain is a different domain and has to be listed itself.
    """
    if not SIGNUP_DOMAINS:
        return True
    local, _, domain = email.partition('@')
    return bool(local) and domain.lower() in SIGNUP_DOMAINS


@bp.route('/signup', methods=['POST'])
def signup():
    email = request.form.get('email', '').strip().lower()
    password = request.form.get('password', '')
    role = request.form.get('role', 'student').strip().lower()

    if not email or '@' not in email or '.' not in email.split('@')[-1]:
        return redirect(url_for('main.signup_page', error='Enter a valid email address.'))
    if not signup_domain_allowed(email):
        allowed = ' or '.join('@' + d for d in sorted(SIGNUP_DOMAINS))
        return redirect(url_for('main.signup_page',
                                error=f'Sign-up is limited to {allowed} email addresses.'))
    pw_err = validate_password(password)
    if pw_err:
        return redirect(url_for('main.signup_page', error=pw_err))
    if role not in SIGNUP_ROLES:
        return redirect(url_for('main.signup_page', error='Choose Student or Staff.'))
    if is_rate_limited(('signup', client_ip()), limit=SIGNUP_LIMIT):
        return redirect(url_for('main.signup_page',
                                error='Too many account requests from this address. Try again later.'))

    pw_hash = _hash_password(password)
    try:
        with get_db() as db:
            db.execute(
                'INSERT INTO users (email, password_hash, role, status) VALUES (?, ?, ?, ?)',
                (email, pw_hash, role, 'pending'),
            )
    except sqlite3.IntegrityError:
        return redirect(url_for('main.signup_page', error='That email is already registered.'))

    return redirect(url_for('main.login_page',
                            notice='Request submitted. An admin must approve your account before you can sign in.'))


@bp.route('/pending')
@login_required
def pending_page():
    user = current_user()
    if not user:
        session.clear()
        return redirect(url_for('main.login_page'))
    if user['status'] == 'approved':
        return redirect_for_user(user)

    messages = {
        'banned': 'This account has been banned. You cannot use chat or staff tools.',
        'denied': 'This account was not approved. Contact an admin if you think that is a mistake.',
    }
    status_msg = messages.get(
        user['status'],
        'Your account is waiting for an admin to approve it. You cannot use chat or staff tools yet.',
    )
    return (
        read_html('pending.html')
        .replace('__STATUS_MSG__', html.escape(status_msg))
        .replace('__EMAIL__', html.escape(user['email']))
        .replace('__ROLE__', html.escape(user['role']))
    )


@bp.route('/logout', methods=['POST'])
@login_required
def logout():
    session.clear()
    return redirect(url_for('main.login_page'))


@bp.route('/privacy')
def privacy_page():
    user = current_user()
    if user and user['status'] == 'approved':
        nav = _nav_link('/', 'chat', 'Back to chat') + role_nav(user)
    elif user:
        nav = _nav_link('/pending', 'users', 'Account status')
    else:
        nav = _nav_link('/login', 'login', 'Sign in') + _nav_link('/signup', 'user_plus', 'Request access')
    return read_html('privacy.html').replace('__PRIVACY_NAV__', nav)


_TEMP_PW_ALPHABET = 'ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz23456789'


def _hash_reset_token(raw_token):
    return hashlib.sha256(raw_token.encode('utf-8')).hexdigest()


def _generate_temp_password():
    p1 = ''.join(secrets.choice(_TEMP_PW_ALPHABET) for _ in range(4))
    p2 = ''.join(secrets.choice(_TEMP_PW_ALPHABET) for _ in range(4))
    return f'Tmp-{p1}-{p2}'


def smtp_configured():
    return bool(os.environ.get('CSUBOT_SMTP_HOST', '').strip())


def _public_base_url():
    explicit = os.environ.get('CSUBOT_PUBLIC_URL', '').strip().rstrip('/')
    if explicit:
        return explicit
    peer = request.remote_addr or ''
    forwarded_prefix = request.headers.get('X-Forwarded-Prefix', '').strip().rstrip('/')
    if peer in TRUSTED_PROXIES and forwarded_prefix:
        return f'{request.scheme}://{request.host}{forwarded_prefix}'
    return request.url_root.rstrip('/')


def send_reset_email(to_email, reset_url):
    host = os.environ.get('CSUBOT_SMTP_HOST', '').strip()
    if not host:
        return False
    port = int(os.environ.get('CSUBOT_SMTP_PORT', '587'))
    smtp_user = os.environ.get('CSUBOT_SMTP_USER', '').strip()
    smtp_pw = os.environ.get('CSUBOT_SMTP_PASS', '')
    sender = os.environ.get('CSUBOT_SMTP_FROM', '').strip() or smtp_user or f'noreply@{request.host.split(":")[0]}'

    msg = EmailMessage()
    msg['Subject'] = 'CSUBot Password Reset'
    msg['From'] = sender
    msg['To'] = to_email
    msg.set_content(
        'A password reset was requested for your CSUBot account.\n\n'
        f'Reset your password within 15 minutes:\n{reset_url}\n\n'
        'If you did not request this, you can safely ignore this email.'
    )

    try:
        ctx = ssl.create_default_context()
        if port == 465:
            with smtplib.SMTP_SSL(host, port, timeout=10, context=ctx) as server:
                if smtp_user and smtp_pw:
                    server.login(smtp_user, smtp_pw)
                server.send_message(msg)
        else:
            with smtplib.SMTP(host, port, timeout=10) as server:
                server.ehlo()
                if server.has_extn('starttls'):
                    server.starttls(context=ctx)
                    server.ehlo()
                if smtp_user and smtp_pw:
                    server.login(smtp_user, smtp_pw)
                server.send_message(msg)
        return True
    except Exception as e:
        app.logger.warning('SMTP password reset send failed (falling back to admin queue): %s', e)
        return False


def _valid_reset_row(raw_token):
    if not raw_token or len(raw_token) > 200:
        return None
    with get_db() as db:
        return db.execute(
            "SELECT r.*, u.email, u.status FROM password_resets r "
            "JOIN users u ON u.id = r.user_id "
            "WHERE r.token_hash = ? AND r.token_hash != '' AND r.expires_at > ? AND u.status = 'approved'",
            (_hash_reset_token(raw_token), int(time.time())),
        ).fetchone()


@bp.route('/forgot-password', methods=['GET'])
def forgot_password_page():
    user = current_user()
    if user:
        return redirect_for_user(user)
    hint = (
        'Enter your account email to receive a 15-minute reset link.'
        if smtp_configured() else
        'Enter your account email to request a temporary password from an administrator.'
    )
    page = read_html('forgot.html').replace('__FORGOT_HINT__', html.escape(hint))
    return show_box(page, '__ERROR__', request.args.get('error', ''))


@bp.route('/forgot-password', methods=['POST'])
def forgot_password():
    email = request.form.get('email', '').strip().lower()
    if not email or '@' not in email or '.' not in email.split('@')[-1]:
        return redirect(url_for('main.forgot_password_page', error='Enter a valid email address.'))

    ip = client_ip()
    if is_rate_limited(('forgot', ip), limit=FORGOT_LIMIT):
        return redirect(url_for('main.forgot_password_page',
                                error='Too many reset requests from this address. Try again later.'))

    use_smtp = smtp_configured()
    notice = (
        'If an approved account exists for that email, a 15-minute reset link has been sent.'
        if use_smtp else
        'If an approved account exists for that email, your reset request has been sent to an administrator.'
    )

    user = get_user_by_email(email)
    if not user or user['status'] != 'approved':
        return redirect(url_for('main.login_page', notice=notice))

    now = int(time.time())
    with get_db() as db:
        existing = db.execute('SELECT requested_at FROM password_resets WHERE user_id = ?', (user['id'],)).fetchone()
        if existing and now - int(existing['requested_at']) < RESET_COOLDOWN:
            return redirect(url_for('main.login_page', notice=notice))

    delivered_smtp = False
    token_hash = ''
    expires_at = 0
    if use_smtp:
        raw_token = secrets.token_urlsafe(32)
        reset_url = f'{_public_base_url()}/reset-password?token={url_quote(raw_token)}'
        if send_reset_email(user['email'], reset_url):
            delivered_smtp = True
            token_hash = _hash_reset_token(raw_token)
            expires_at = now + RESET_SECONDS

    delivery = 'smtp' if delivered_smtp else 'admin'
    with get_db() as db:
        db.execute("""
            INSERT INTO password_resets (user_id, token_hash, expires_at, delivery, requested_at, ip)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                token_hash = excluded.token_hash,
                expires_at = excluded.expires_at,
                delivery = excluded.delivery,
                requested_at = excluded.requested_at,
                ip = excluded.ip
        """, (user['id'], token_hash, expires_at, delivery, now, ip))

    if use_smtp and not delivered_smtp:
        notice = 'Email delivery is currently unavailable, so your reset request was queued for an administrator.'
    return redirect(url_for('main.login_page', notice=notice))


@bp.route('/reset-password', methods=['GET'])
def reset_password_page():
    raw_token = request.args.get('token', '').strip()
    if not _valid_reset_row(raw_token):
        return redirect(url_for('main.forgot_password_page',
                                error='This password reset link is invalid or has expired. Request a new one.'))
    page = read_html('reset.html').replace('__TOKEN__', html.escape(raw_token, quote=True))
    return show_box(page, '__ERROR__', request.args.get('error', ''))


@bp.route('/reset-password', methods=['POST'])
def reset_password():
    raw_token = request.form.get('token', '').strip()
    row = _valid_reset_row(raw_token)
    if not row:
        return redirect(url_for('main.forgot_password_page',
                                error='This password reset link is invalid or has expired. Request a new one.'))
    password = request.form.get('password', '')
    confirm = request.form.get('confirm_password', '')
    pw_err = validate_password(password) or ('Passwords do not match.' if password != confirm else None)
    if pw_err:
        page = read_html('reset.html').replace('__TOKEN__', html.escape(raw_token, quote=True))
        return show_box(page, '__ERROR__', pw_err), 400

    pw_hash = _hash_password(password)
    with get_db() as db:
        db.execute('UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?',
                   (pw_hash, row['user_id']))
        db.execute('DELETE FROM password_resets WHERE user_id = ?', (row['user_id'],))
        db.execute('DELETE FROM login_attempts WHERE LOWER(email) = ?', (row['email'].lower(),))
    session.clear()
    return redirect(url_for('main.login_page', notice='Password updated. Sign in with your new password.'))


@bp.route('/change-password', methods=['GET'])
@login_required
def change_password_page():
    user = current_user()
    if not user:
        session.clear()
        return redirect(url_for('main.login_page'))
    if user['status'] != 'approved':
        return redirect(url_for('main.pending_page'))
    page = read_html('change_password.html').replace('__EMAIL__', html.escape(user['email']))
    return show_box(page, '__ERROR__', request.args.get('error', ''))


@bp.route('/change-password', methods=['POST'])
@login_required
def change_password():
    user = current_user()
    if not user:
        session.clear()
        return redirect(url_for('main.login_page'))
    if user['status'] != 'approved':
        return redirect(url_for('main.pending_page'))

    password = request.form.get('password', '')
    confirm = request.form.get('confirm_password', '')
    pw_err = validate_password(password)
    if pw_err:
        return redirect(url_for('main.change_password_page', error=pw_err))
    if password != confirm:
        return redirect(url_for('main.change_password_page', error='Passwords do not match.'))
    if bcrypt.checkpw(password.encode('utf-8'), user['password_hash'].encode('utf-8')):
        return redirect(url_for('main.change_password_page',
                                error='Choose a new password different from your temporary password.'))

    pw_hash = _hash_password(password)
    with get_db() as db:
        db.execute('UPDATE users SET password_hash = ?, must_change_password = 0 WHERE id = ?',
                   (pw_hash, user['id']))
        db.execute('DELETE FROM password_resets WHERE user_id = ?', (user['id'],))
    session['pw_tag'] = _pw_tag(pw_hash)
    return redirect_for_user(get_user_by_id(user['id']))


def _account_rows(users, pending=False):
    if not users:
        return '<p class="empty">None.</p>'
    me = current_user()
    me_id = me['id'] if me else None
    token = csrf_field()
    rows = [
        '<table class="accounts"><thead><tr>'
        '<th scope="col">Email</th><th scope="col">Role</th><th scope="col">Status</th>'
        '<th scope="col"><span class="sr-only">Actions</span></th></tr></thead><tbody>'
    ]
    for u in users:
        uid = int(u['id'])
        email = u['email']
        actions = ''
        if pending:
            actions = '<div class="row-actions">' + ''.join([
                _post_btn('/admin/approve', token, {'user_id': uid}, 'Approve', 'btn-ok', f'Approve {email}'),
                _post_btn('/admin/deny', token, {'user_id': uid}, 'Deny', 'btn-no', f'Deny {email}'),
            ]) + '</div>'
        elif u['role'] != 'admin' and uid != me_id:
            btns = []
            if u['status'] == 'banned':
                btns.append(_post_btn('/admin/unban', token, {'user_id': uid}, 'Unban', 'btn-ok', f'Unban {email}'))
            elif u['status'] == 'denied':
                btns.append(_post_btn('/admin/approve', token, {'user_id': uid}, 'Approve', 'btn-ok', f'Approve {email}'))
            elif u['status'] == 'approved':
                btns.append(_post_btn('/admin/reset-password', token, {'user_id': uid},
                                      'Reset password', 'btn-secondary', f'Reset password for {email}'))
                btns.append(_post_btn('/admin/ban', token, {'user_id': uid}, 'Ban', 'btn-no', f'Ban {email}'))
            if u['status'] in ('approved', 'denied') and u['role'] in SIGNUP_ROLES:
                next_role = 'staff' if u['role'] == 'student' else 'student'
                btns.append(_post_btn('/admin/role', token, {'user_id': uid, 'role': next_role},
                                      f'Make {next_role}', 'btn-secondary', f'Make {email} {next_role}'))
            if btns:
                actions = '<div class="row-actions">' + ''.join(btns) + '</div>'
        rows.append(
            '<tr>'
            f'<td>{html.escape(email)}</td>'
            f'<td class="col-nowrap">{html.escape(u["role"])}</td>'
            f'<td class="col-nowrap">{html.escape(u["status"])}</td>'
            f'<td class="col-action">{actions}</td>'
            '</tr>'
        )
    rows.append('</tbody></table>')
    return ''.join(rows)


def _reset_request_rows(requests_list):
    if not requests_list:
        return '<p class="empty">None.</p>'
    token = csrf_field()
    rows = [
        '<table class="accounts"><thead><tr>'
        '<th scope="col">Email</th><th scope="col">Role</th><th scope="col">Requested</th>'
        '<th scope="col"><span class="sr-only">Actions</span></th></tr></thead><tbody>'
    ]
    for r in requests_list:
        uid = int(r['user_id'])
        email = r['email']
        when = time.strftime('%Y-%m-%d %H:%M', time.localtime(int(r['requested_at'])))
        actions = '<div class="row-actions">' + ''.join([
            _post_btn('/admin/reset-password', token, {'user_id': uid},
                      'Issue temp password', 'btn-ok', f'Issue temporary password for {email}'),
            _post_btn('/admin/reset-dismiss', token, {'user_id': uid},
                      'Dismiss', 'btn-no', f'Dismiss reset request for {email}'),
        ]) + '</div>'
        rows.append(
            '<tr>'
            f'<td>{html.escape(email)}</td>'
            f'<td class="col-nowrap">{html.escape(r["role"])}</td>'
            f'<td class="col-nowrap">{html.escape(when)}</td>'
            f'<td class="col-action">{actions}</td>'
            '</tr>'
        )
    rows.append('</tbody></table>')
    return ''.join(rows)


@bp.route('/admin')
@approved_required('admin')
def admin_page():
    actor_filter = request.args.get('actor', '').strip().lower()
    with get_db() as db:
        pending = db.execute(
            "SELECT * FROM users WHERE status = 'pending' ORDER BY created_at LIMIT ?",
            (ADMIN_LIST_ROWS,),
        ).fetchall()
        resets = db.execute(
            "SELECT r.user_id, r.requested_at, u.email, u.role "
            "FROM password_resets r JOIN users u ON u.id = r.user_id "
            "WHERE r.delivery = 'admin' AND u.status = 'approved' AND u.role != 'admin' "
            "ORDER BY r.requested_at DESC LIMIT ?",
            (ADMIN_LIST_ROWS,),
        ).fetchall()
        everyone = db.execute('SELECT * FROM users ORDER BY created_at DESC LIMIT ?', (ADMIN_LIST_ROWS,)).fetchall()
        actors = db.execute(
            'SELECT actor_email, COUNT(*) AS edits FROM staff_audit GROUP BY actor_email ORDER BY MAX(id) DESC'
        ).fetchall()
        if actor_filter:
            audits = db.execute(
                'SELECT * FROM staff_audit WHERE LOWER(actor_email) = ? ORDER BY id DESC LIMIT ?',
                (actor_filter, STAFF_AUDIT_ROWS),
            ).fetchall()
        else:
            audits = db.execute('SELECT * FROM staff_audit ORDER BY id DESC LIMIT ?', (STAFF_AUDIT_ROWS,)).fetchall()
        api_keys = db.execute(
            'SELECT id, label, created_by, created_at, revoked_at FROM api_keys ORDER BY id DESC LIMIT ?',
            (ADMIN_LIST_ROWS,),
        ).fetchall()

    flash = g.pop('admin_flash', None) or session.pop('admin_flash', None) or request.args.get('flash', '')
    return (
        read_html('admin.html')
        .replace('__FLASH_CLASS__', _flash_class(flash))
        .replace('__FLASH__', html.escape(flash) if flash else '')
        .replace('__PENDING__', _account_rows(pending, pending=True))
        .replace('__RESETS__', _reset_request_rows(resets))
        .replace('__ALL__', _account_rows(everyone, pending=False))
        .replace('__API_KEYS__', _api_key_rows(api_keys))
        .replace('__STAFF_AUDIT__', _audit_section(audits, actors, actor_filter))
    )


def _api_key_rows(keys):
    if not keys:
        return '<p class="empty">No API keys yet.</p>'
    token = csrf_field()
    rows = [
        '<table class="accounts"><thead><tr>'
        '<th scope="col">Label</th><th scope="col">Created</th><th scope="col">Status</th>'
        '<th scope="col"><span class="sr-only">Actions</span></th></tr></thead><tbody>'
    ]
    for k in keys:
        created = time.strftime('%Y-%m-%d %H:%M', time.localtime(int(k['created_at'])))
        action = ''
        if not k['revoked_at']:
            btn = _post_btn('/admin/api-keys/revoke', token, {'key_id': int(k['id'])},
                            'Revoke', 'btn-no', f'Revoke API key {k["label"]}')
            action = f'<div class="row-actions">{btn}</div>'
        rows.append(
            '<tr>'
            f'<td>{html.escape(k["label"])}</td>'
            f'<td class="col-nowrap">{html.escape(created)} by {html.escape(k["created_by"])}</td>'
            f'<td class="col-nowrap">{"revoked" if k["revoked_at"] else "active"}</td>'
            f'<td class="col-action">{action}</td>'
            '</tr>'
        )
    rows.append('</tbody></table>')
    return ''.join(rows)


@bp.route('/admin/api-keys/create', methods=['POST'])
@approved_required('admin')
def admin_api_key_create():
    label = ' '.join(request.form.get('label', '').split())[:80]
    if not label:
        return redirect(url_for('main.admin_page', flash='Invalid: give the API key a label.'))
    key = API_KEY_PREFIX + secrets.token_urlsafe(32)
    with get_db() as db:
        db.execute('INSERT INTO api_keys (key_hash, label, created_by) VALUES (?, ?, ?)',
                   (_hash_api_key(key), label, current_user()['email']))
    # The key goes out in this one response only: not into a URL, the session cookie, or a log.
    g.admin_flash = f'New API key for "{label}": {key} — copy it now. It cannot be shown again.'
    return admin_page()


@bp.route('/admin/api-keys/revoke', methods=['POST'])
@approved_required('admin')
def admin_api_key_revoke():
    key_id = _form_int('key_id')
    if key_id:
        with get_db() as db:
            db.execute("UPDATE api_keys SET revoked_at = strftime('%s','now') WHERE id = ? AND revoked_at IS NULL",
                       (key_id,))
            db.execute('DELETE FROM rate_events WHERE bucket = ?', (f'apikey:{key_id}',))
    return redirect(url_for('main.admin_page', flash='API key revoked.'))


def _set_status(user_id, status):
    if user_id:
        with get_db() as db:
            db.execute('UPDATE users SET status = ? WHERE id = ? AND role != ?', (status, user_id, 'admin'))


@bp.route('/admin/approve', methods=['POST'])
@approved_required('admin')
def admin_approve():
    _set_status(_form_int('user_id'), 'approved')
    return redirect(url_for('main.admin_page', flash='Account approved.'))


@bp.route('/admin/deny', methods=['POST'])
@approved_required('admin')
def admin_deny():
    _set_status(_form_int('user_id'), 'denied')
    return redirect(url_for('main.admin_page', flash='Account denied.'))


@bp.route('/admin/ban', methods=['POST'])
@approved_required('admin')
def admin_ban():
    _set_status(_form_int('user_id'), 'banned')
    return redirect(url_for('main.admin_page', flash='Account banned.'))


@bp.route('/admin/unban', methods=['POST'])
@approved_required('admin')
def admin_unban():
    _set_status(_form_int('user_id'), 'approved')
    return redirect(url_for('main.admin_page', flash='Account unbanned.'))


@bp.route('/admin/role', methods=['POST'])
@approved_required('admin')
def admin_role():
    uid = _form_int('user_id')
    role = request.form.get('role', '').strip().lower()
    me = current_user()
    if role not in SIGNUP_ROLES or not uid or (me and uid == me['id']):
        return redirect(url_for('main.admin_page', flash='Invalid role change.'))
    with get_db() as db:
        db.execute('UPDATE users SET role = ? WHERE id = ? AND role != ?', (role, uid, 'admin'))
    return redirect(url_for('main.admin_page', flash=f'Role updated to {role}.'))


@bp.route('/admin/reset-password', methods=['POST'])
@approved_required('admin')
def admin_reset_password():
    uid = _form_int('user_id')
    me = current_user()
    target = get_user_by_id(uid) if uid else None
    if not target or target['role'] == 'admin' or (me and target['id'] == me['id']):
        return redirect(url_for('main.admin_page', flash='Invalid account for password reset.'))

    temp_pw = _generate_temp_password()
    pw_hash = _hash_password(temp_pw)
    with get_db() as db:
        db.execute(
            'UPDATE users SET password_hash = ?, must_change_password = 1 WHERE id = ? AND role != ?',
            (pw_hash, uid, 'admin'),
        )
        db.execute('DELETE FROM password_resets WHERE user_id = ?', (uid,))
        db.execute('DELETE FROM login_attempts WHERE LOWER(email) = ?', (target['email'].lower(),))
    session['admin_flash'] = (
        f"Temporary password for {target['email']}: {temp_pw} — "
        "share this with them privately. They must choose a new password as soon as they sign in."
    )
    return redirect(url_for('main.admin_page'))


@bp.route('/admin/reset-dismiss', methods=['POST'])
@approved_required('admin')
def admin_reset_dismiss():
    uid = _form_int('user_id')
    if uid:
        with get_db() as db:
            db.execute('DELETE FROM password_resets WHERE user_id = ?', (uid,))
    return redirect(url_for('main.admin_page', flash='Reset request dismissed.'))


def _safe_knowledge_file(name):
    if name not in KNOWLEDGE_FILES:
        return None
    path = os.path.realpath(os.path.join(KNOWLEDGE_DIR, name))
    root = os.path.realpath(KNOWLEDGE_DIR)
    return path if path.startswith(root + os.sep) else None


VERSION_RE = re.compile(r'\d{8}-\d{6}(?:-\d+)?')


def _read_text(path):
    if not os.path.isfile(path):
        return ''
    with open(path, encoding='utf-8') as f:
        return f.read()


def _write_text(path, text):
    fd, partial = tempfile.mkstemp(dir=os.path.dirname(path), prefix='.csubot-')
    try:
        with os.fdopen(fd, 'w', encoding='utf-8') as f:
            f.write(text)
        if os.path.exists(path):
            os.chmod(partial, os.stat(path).st_mode & 0o777)
        os.replace(partial, path)
    finally:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(partial)


def _file_revision(content):
    return hashlib.sha256(content.encode('utf-8')).hexdigest()


# Gunicorn runs one threaded worker. Serialize the entire revision check, history and write.
_file_locks = {name: threading.Lock() for name in KNOWLEDGE_FILES}


def _edit_conflict(filename, draft=None):
    latest = html.escape(url_for('main.staff_page', file=filename), quote=True)
    draft_html = ''
    if draft is not None:
        draft_html = ('<p>Copy your edits into the latest version before saving again.</p>'
                      '<label for="draft">Your unsaved draft</label>'
                      f'<textarea id="draft" rows="18" readonly>{html.escape(draft)}</textarea>')
    return (
        '<!doctype html><html lang="en"><meta charset="utf-8"><title>File changed</title>'
        '<main><h1>File changed</h1><p>Your editor is out of date. The current file was preserved.</p>'
        f'{draft_html}<p><a href="{latest}" target="_blank" rel="noopener">Open the latest version</a>'
        '</p></main></html>', 409
    )


def _clean_text(text):
    return text.replace('\r\n', '\n').replace('\r', '\n').rstrip('\n') + '\n'


def list_versions(filename):
    folder = os.path.join(HISTORY_DIR, filename)
    if not os.path.isdir(folder):
        return []
    return sorted(
        (n[:-3] for n in os.listdir(folder) if n.endswith('.md') and VERSION_RE.fullmatch(n[:-3])),
        reverse=True,
    )


def version_label(version):
    v = version
    return f'{v[0:4]}-{v[4:6]}-{v[6:8]} {v[9:11]}:{v[11:13]}:{v[13:15]}'


def keep_version(filename, text):
    folder = os.path.join(HISTORY_DIR, filename)
    os.makedirs(folder, exist_ok=True)
    stamp = time.strftime('%Y%m%d-%H%M%S')
    version, n = stamp, 1
    while os.path.exists(os.path.join(folder, version + '.md')):
        n += 1
        version = f'{stamp}-{n}'
    _write_text(os.path.join(folder, version + '.md'), text)
    for old in list_versions(filename)[HISTORY_KEPT:]:
        os.remove(os.path.join(folder, old + '.md'))
    return version


def log_change(action, filename, detail=''):
    os.makedirs(HISTORY_DIR, exist_ok=True)
    line = '\t'.join([time.strftime('%Y-%m-%d %H:%M:%S'), session.get('email', '?'), action, filename, detail])
    with open(os.path.join(HISTORY_DIR, 'changes.log'), 'a', encoding='utf-8') as f:
        f.write(line + '\n')


_ACTION_LABELS = {
    'save_file': 'Edited file',
    'restore_file': 'Restored file',
    'revert_file': 'Reverted file',
    'faq_add': 'Added FAQ',
    'faq_update': 'Edited FAQ',
    'faq_delete': 'Deleted FAQ',
    'faq_revert': 'Reverted FAQ',
}


def _compute_diff(before_text, after_text, detail=''):
    raw = list(difflib.unified_diff(
        (before_text or '').splitlines(),
        (after_text or '').splitlines(),
        fromfile='before', tofile='after', lineterm='', n=2,
    ))
    body = [l for l in raw if not l.startswith(('--- ', '+++ '))]
    added = sum(1 for l in body if l.startswith('+'))
    removed = sum(1 for l in body if l.startswith('-'))
    summary = f'+{added} / -{removed} lines' + (f' ({detail})' if detail else '')
    return summary, '\n'.join(body[:300])


def record_staff_audit(action, target, before_text, after_text, restore_data=None, detail=''):
    user = current_user()
    actor_id = user['id'] if user else session.get('user_id')
    actor_email = (user['email'] if user else session.get('email')) or '?'
    summary, diff_text = _compute_diff(before_text, after_text, detail=detail)
    payload = json.dumps(restore_data) if restore_data else ''
    try:
        with get_db() as db:
            db.execute(
                'INSERT INTO staff_audit '
                '(actor_id, actor_email, ip, action, target, summary, diff_text, restore_data) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                (actor_id, actor_email, client_ip(), action, target, summary, diff_text, payload),
            )
            db.execute(
                'DELETE FROM staff_audit WHERE id NOT IN '
                '(SELECT id FROM staff_audit ORDER BY id DESC LIMIT ?)',
                (STAFF_AUDIT_KEPT,),
            )
    except sqlite3.Error as e:
        app.logger.warning('Could not record staff audit entry: %s', e)


def _render_diff_html(diff_text):
    if not diff_text:
        return '<div class="diff-box"><div class="diff-line diff-ctx">(no line changes)</div></div>'
    out = ['<div class="diff-box">']
    for line in diff_text.splitlines():
        esc = html.escape(line) or '&nbsp;'
        if line.startswith('@@'):
            cls = 'diff-hunk'
        elif line.startswith('+'):
            cls = 'diff-add'
        elif line.startswith('-'):
            cls = 'diff-del'
        else:
            cls = 'diff-ctx'
        out.append(f'<div class="diff-line {cls}">{esc}</div>')
    out.append('</div>')
    return ''.join(out)


def _audit_section(audits, actors, actor_filter):
    pills = []
    if actors:
        pills.append(f'<a class="{"active" if not actor_filter else ""}" href="{APP_PREFIX}/admin">All editors</a>')
        for a in actors:
            email = a['actor_email']
            cls = 'active' if email.lower() == actor_filter else ''
            pills.append(
                f'<a class="{cls}" href="{APP_PREFIX}/admin?actor={url_quote(email)}">'
                f'{html.escape(email)} ({int(a["edits"])})</a>'
            )
    filter_bar = f'<div class="file-tabs">{"".join(pills)}</div>' if pills else ''
    if not audits:
        return filter_bar + '<p class="empty">No knowledge or FAQ changes recorded yet.</p>'

    token = csrf_field()
    rows = [
        filter_bar,
        '<div class="table-wrap"><table class="accounts"><thead><tr>'
        '<th scope="col">When</th><th scope="col">Staff / Admin</th>'
        '<th scope="col">Change</th><th scope="col">Diff</th>'
        '<th scope="col"><span class="sr-only">Actions</span></th>'
        '</tr></thead><tbody>',
    ]
    for item in audits:
        aid = int(item['id'])
        when = time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(int(item['created_at'])))
        label = _ACTION_LABELS.get(item['action'], item['action'])
        diff_cell = (
            '<details class="audit-details">'
            f'<summary>{html.escape(item["summary"])}</summary>'
            f'{_render_diff_html(item["diff_text"])}'
            '</details>'
        )
        action_cell = ''
        if item['reverted']:
            action_cell = '<span class="audit-reverted">Reverted</span>'
        elif item['restore_data']:
            fields = {'audit_id': aid}
            if actor_filter:
                fields['actor'] = actor_filter
            btn = _post_btn('/admin/audit/revert', token, fields, 'Revert', 'btn-no',
                            f'Revert {item["target"]} by {item["actor_email"]}')
            action_cell = f'<div class="row-actions">{btn}</div>'

        rows.append(
            '<tr>'
            f'<td class="col-nowrap">{html.escape(when)}</td>'
            f'<td><div><strong>{html.escape(item["actor_email"])}</strong></div>'
            f'<div class="audit-ip">IP: {html.escape(item["ip"] or "—")}</div></td>'
            f'<td><div><span class="audit-badge">{html.escape(label)}</span> '
            f'<strong>{html.escape(item["target"])}</strong></div></td>'
            f'<td class="col-answer">{diff_cell}</td>'
            f'<td class="col-action">{action_cell}</td>'
            '</tr>'
        )
    rows.append('</tbody></table></div>')
    return ''.join(rows)


@bp.route('/admin/audit/revert', methods=['POST'])
@approved_required('admin')
def admin_audit_revert():
    aid = _form_int('audit_id')
    actor_filter = request.form.get('actor', '').strip().lower()
    extra = {'actor': actor_filter} if actor_filter else {}
    if not aid:
        return redirect(url_for('main.admin_page', flash='Invalid audit entry.', **extra))

    with get_db() as db:
        row = db.execute('SELECT * FROM staff_audit WHERE id = ?', (aid,)).fetchone()
    if not row or not row['restore_data']:
        return redirect(url_for('main.admin_page', flash='Invalid audit entry.', **extra))
    if row['reverted']:
        return redirect(url_for('main.admin_page', flash='Invalid: that change was already reverted.', **extra))

    try:
        data = json.loads(row['restore_data'])
    except ValueError:
        return redirect(url_for('main.admin_page', flash='Invalid audit snapshot.', **extra))

    kind = data.get('kind')
    if kind == 'file':
        filename = data.get('filename', '')
        path = _safe_knowledge_file(filename)
        if not path:
            return redirect(url_for('main.admin_page', flash='Invalid file in audit entry.', **extra))
        with _file_locks[filename]:
            expected = data.get('after_revision')
            if expected and _file_revision(_read_text(path)) != expected:
                return _edit_conflict(filename)
            replace_knowledge_file(filename, path, data.get('content', ''), 'revert', f'reverted #{aid}')
    elif kind == 'faq_add':
        faq_id = int(data.get('faq_id', 0))
        old_text = ''
        with get_db() as db:
            existing = db.execute('SELECT question, answer FROM faqs WHERE id = ?', (faq_id,)).fetchone()
            if existing:
                old_text = f'Q: {existing["question"]}\nA: {existing["answer"]}'
                db.execute('DELETE FROM faqs WHERE id = ?', (faq_id,))
        refresh_knowledge()
        record_staff_audit('faq_revert', f'FAQ #{faq_id}', old_text, '', detail=f'reverted #{aid}')
    elif kind == 'faq_update':
        faq_id = int(data.get('faq_id', 0))
        old_q = data.get('question', '')[:500]
        old_a = data.get('answer', '')[:4000]
        prev_text = ''
        with get_db() as db:
            existing = db.execute('SELECT question, answer FROM faqs WHERE id = ?', (faq_id,)).fetchone()
            if existing:
                prev_text = f'Q: {existing["question"]}\nA: {existing["answer"]}'
                db.execute(
                    'UPDATE faqs SET question = ?, answer = ?, updated_at = strftime("%s","now") WHERE id = ?',
                    (old_q, old_a, faq_id),
                )
            else:
                db.execute('INSERT INTO faqs (question, answer) VALUES (?, ?)', (old_q, old_a))
        refresh_knowledge()
        record_staff_audit('faq_revert', f'FAQ #{faq_id}', prev_text, f'Q: {old_q}\nA: {old_a}',
                           detail=f'reverted #{aid}')
    elif kind == 'faq_delete':
        old_q = data.get('question', '')[:500]
        old_a = data.get('answer', '')[:4000]
        with get_db() as db:
            new_id = db.execute('INSERT INTO faqs (question, answer) VALUES (?, ?)', (old_q, old_a)).lastrowid
        refresh_knowledge()
        record_staff_audit('faq_revert', f'FAQ #{new_id}', '', f'Q: {old_q}\nA: {old_a}',
                           detail=f'reverted #{aid}')
    else:
        return redirect(url_for('main.admin_page', flash='Invalid audit snapshot.', **extra))

    with get_db() as db:
        db.execute('UPDATE staff_audit SET reverted = 1 WHERE id = ?', (aid,))
    return redirect(url_for('main.admin_page', flash=f'Reverted {row["target"]} (change #{aid}).', **extra))


def replace_knowledge_file(filename, path, text, action, detail=''):
    current = _read_text(path)
    if current.strip():
        keep_version(filename, current)
    _write_text(path, text)
    refresh_knowledge()
    log_change(action, filename, detail)
    snapshot = {'kind': 'file', 'filename': filename, 'content': current,
                'after_revision': _file_revision(text)} if current else None
    record_staff_audit(f'{action}_file', filename, current, text, snapshot, detail=detail)


@bp.route('/staff')
@approved_required('staff', 'admin')
def staff_page():
    filename = request.args.get('file', 'library.md')
    if filename not in KNOWLEDGE_FILES:
        filename = 'library.md'
    path = _safe_knowledge_file(filename)
    content = _read_text(path) if path else ''
    revision = _file_revision(content)
    token = csrf_field()

    links = [
        f'<a class="{"active" if name == filename else ""}" '
        f'href="{APP_PREFIX}/staff?file={html.escape(name)}">{html.escape(name)}</a>'
        for name in KNOWLEDGE_FILES
    ]

    with get_db() as db:
        faqs = db.execute('SELECT id, question, answer FROM faqs ORDER BY id DESC').fetchall()
        unanswered = db.execute(
            'SELECT id, question, times, last_day FROM unanswered WHERE topic_rewritten = 1 '
            'ORDER BY last_day DESC, times DESC, id DESC LIMIT ?',
            (STAFF_LIST_ROWS,),
        ).fetchall()
        unhelpful = db.execute(
            'SELECT id, question, answer, day FROM feedback WHERE helpful = 0 AND topic_rewritten = 1 ORDER BY id DESC LIMIT ?',
            (STAFF_LIST_ROWS,),
        ).fetchall()
        good, bad = db.execute(
            'SELECT COALESCE(SUM(helpful = 1), 0), COALESCE(SUM(helpful = 0), 0) FROM feedback WHERE day >= ?',
            (_day_offset(30),),
        ).fetchone()

    faq_html = ['<p class="empty">No FAQs yet.</p>'] if not faqs else []
    for faq in faqs:
        fid = int(faq['id'])
        form_id = f'faq-form-{fid}'
        del_form = _post_btn('/staff/faq/delete', token, {'faq_id': fid}, 'Delete', 'submit-btn danger')
        faq_html.append(
            '<div class="faq-item">'
            f'<form id="{form_id}" class="faq-fields" method="POST" action="{APP_PREFIX}/staff/faq/update">'
            f'{token}<input type="hidden" name="faq_id" value="{fid}"/>'
            '<div class="faq-field">'
            f'<label class="field-label" for="faq-q-{fid}">Question</label>'
            f'<input id="faq-q-{fid}" type="text" name="question" value="{html.escape(faq["question"], quote=True)}" required/>'
            '</div>'
            '<div class="faq-field">'
            f'<label class="field-label" for="faq-a-{fid}">Answer</label>'
            f'<textarea id="faq-a-{fid}" name="answer" rows="3" required>{html.escape(faq["answer"])}</textarea>'
            '</div>'
            '</form>'
            '<div class="faq-actions">'
            f'<button class="submit-btn" type="submit" form="{form_id}">Save FAQ</button>'
            f'{del_form}'
            '</div>'
            '</div>'
        )

    def dismiss_btn(kind, row_id, label):
        return _post_btn(f'/staff/{kind}/dismiss', token, {'row_id': int(row_id)},
                         'Dismiss', 'btn-no', f'Dismiss: {label}')

    if unanswered:
        rows = ''.join(
            '<tr>'
            f'<td class="col-question">{html.escape(u["question"])}</td>'
            f'<td class="col-nowrap">{int(u["times"])}</td>'
            f'<td class="col-nowrap">{html.escape(u["last_day"])}</td>'
            f'<td class="col-action"><div class="row-actions">{dismiss_btn("unanswered", u["id"], u["question"])}</div></td>'
            '</tr>'
            for u in unanswered
        )
        unanswered_html = (
            '<div class="table-wrap"><table class="accounts"><thead><tr>'
            '<th scope="col">Question</th><th scope="col">Times asked</th>'
            '<th scope="col">Last asked</th><th scope="col"><span class="sr-only">Actions</span></th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div>'
        )
    else:
        unanswered_html = '<p class="empty">None yet.</p>'

    feedback_html = f'<p class="lede">Last 30 days: {int(good)} answers marked helpful, {int(bad)} marked not helpful.</p>'
    if unhelpful:
        rows = ''.join(
            '<tr>'
            f'<td class="col-question">{html.escape(f["question"])}</td>'
            f'<td class="col-answer">{html.escape(f["answer"])}</td>'
            f'<td class="col-nowrap">{html.escape(f["day"])}</td>'
            f'<td class="col-action"><div class="row-actions">{dismiss_btn("feedback", f["id"], f["question"])}</div></td>'
            '</tr>'
            for f in unhelpful
        )
        feedback_html += (
            '<div class="table-wrap"><table class="accounts"><thead><tr>'
            '<th scope="col">Question</th><th scope="col">Answer CSUBot gave</th>'
            '<th scope="col">Day</th><th scope="col"><span class="sr-only">Actions</span></th>'
            f'</tr></thead><tbody>{rows}</tbody></table></div>'
        )
    else:
        feedback_html += '<p class="empty">No anonymized feedback topics to review.</p>'

    history_html = ''
    versions = list_versions(filename)
    if versions:
        opts = ''.join(f'<option value="{v}">{version_label(v)}</option>' for v in versions)
        history_html = (
            f'<form class="field" method="POST" action="{APP_PREFIX}/staff/restore-file" style="margin-top:20px;">'
            f'{token}<input type="hidden" name="filename" value="{html.escape(filename)}"/>'
            f'<input type="hidden" name="revision" value="{revision}"/>'
            f'<label for="version">Earlier versions of {html.escape(filename)}</label>'
            f'<select id="version" name="version">{opts}</select>'
            '<button class="submit-btn" type="submit">Restore this version</button>'
            '</form>'
        )

    user = current_user()
    admin_link = _nav_link('/admin', 'users', 'Approve users') if user['role'] == 'admin' else ''
    flash = request.args.get('flash', '')
    return (
        read_html('staff.html')
        .replace('__ADMIN_LINK__', admin_link)
        .replace('__FLASH_CLASS__', _flash_class(flash))
        .replace('__FLASH__', html.escape(flash) if flash else '')
        .replace('__FILE_LINKS__', ''.join(links))
        .replace('__HISTORY__', history_html)
        .replace('__FILENAME__', html.escape(filename))
        .replace('__REVISION__', revision)
        .replace('__UNANSWERED__', unanswered_html)
        .replace('__FEEDBACK__', feedback_html)
        .replace('__FAQS__', ''.join(faq_html))
        # Replaced last so staff-authored file text is never treated as a placeholder.
        .replace('__FILE_CONTENT__', html.escape(content))
    )


@bp.route('/staff/save-file', methods=['POST'])
@approved_required('staff', 'admin')
def staff_save_file():
    filename = request.form.get('filename', '')
    path = _safe_knowledge_file(filename)
    if not path:
        return redirect(url_for('main.staff_page', flash='Invalid file.'))
    content = request.form.get('content', '')
    if not content.strip():
        return redirect(url_for('main.staff_page', file=filename,
                                flash=f'Not saved: that would leave {filename} empty.'))
    content = _clean_text(content)
    with _file_locks[filename]:
        current = _read_text(path)
        if request.form.get('revision') != _file_revision(current):
            return _edit_conflict(filename, content)
        if content == _clean_text(current):
            return redirect(url_for('main.staff_page', file=filename, flash='No changes to save.'))
        replace_knowledge_file(filename, path, content, 'save')
    flash = f'Saved {filename}. The version before this save is kept under Earlier versions.'
    if filename == SAFETY_FILE:
        missing = missing_safety_sections(content)
        if missing:
            flash += (' Warning: the section "' + '", "'.join(missing) + '" is missing or empty, '
                      'so CSUBot uses a short built-in reply with only 911 and 988 for it. '
                      'Add it back under that exact title.')
    else:
        too_long = long_sections(content)
        if too_long:
            flash += (' Warning: the section "' + '", "'.join(too_long) + f'" is over {MAX_CHUNK_CHARS} '
                      'characters, and CSUBot reads only the first part of it. '
                      'Split it with another ## heading.')
    return redirect(url_for('main.staff_page', file=filename, flash=flash))


@bp.route('/staff/restore-file', methods=['POST'])
@approved_required('staff', 'admin')
def staff_restore_file():
    filename = request.form.get('filename', '')
    version = request.form.get('version', '')
    path = _safe_knowledge_file(filename)
    if not path or not VERSION_RE.fullmatch(version):
        return redirect(url_for('main.staff_page', flash='Invalid file or version.'))
    source = os.path.join(HISTORY_DIR, filename, version + '.md')
    with _file_locks[filename]:
        if not os.path.isfile(source):
            return redirect(url_for('main.staff_page', file=filename, flash='That version is no longer kept.'))
        if request.form.get('revision') != _file_revision(_read_text(path)):
            return _edit_conflict(filename)
        replace_knowledge_file(filename, path, _read_text(source), 'restore', version)
    return redirect(url_for('main.staff_page', file=filename,
                            flash=f'Restored {filename} from {version_label(version)}.'))


@bp.route('/staff/faq/add', methods=['POST'])
@approved_required('staff', 'admin')
def staff_faq_add():
    question = request.form.get('question', '').strip()[:500]
    answer = request.form.get('answer', '').strip()[:4000]
    if question and answer:
        with get_db() as db:
            faq_id = db.execute('INSERT INTO faqs (question, answer) VALUES (?, ?)', (question, answer)).lastrowid
        refresh_knowledge()
        record_staff_audit('faq_add', f'FAQ #{faq_id}', '', f'Q: {question}\nA: {answer}',
                           {'kind': 'faq_add', 'faq_id': faq_id})
    return redirect(url_for('main.staff_page', flash='FAQ added.'))


@bp.route('/staff/faq/update', methods=['POST'])
@approved_required('staff', 'admin')
def staff_faq_update():
    faq_id = _form_int('faq_id')
    question = request.form.get('question', '').strip()[:500]
    answer = request.form.get('answer', '').strip()[:4000]
    if faq_id and question and answer:
        before = None
        with get_db() as db:
            prev = db.execute('SELECT question, answer FROM faqs WHERE id = ?', (faq_id,)).fetchone()
            if prev and (prev['question'] != question or prev['answer'] != answer):
                before = (prev['question'], prev['answer'])
                db.execute(
                    'UPDATE faqs SET question = ?, answer = ?, updated_at = strftime("%s","now") WHERE id = ?',
                    (question, answer, faq_id),
                )
        if before is not None:
            refresh_knowledge()
            record_staff_audit(
                'faq_update', f'FAQ #{faq_id}',
                f'Q: {before[0]}\nA: {before[1]}', f'Q: {question}\nA: {answer}',
                {'kind': 'faq_update', 'faq_id': faq_id, 'question': before[0], 'answer': before[1]},
            )
    return redirect(url_for('main.staff_page', flash='FAQ updated.'))


@bp.route('/staff/faq/delete', methods=['POST'])
@approved_required('staff', 'admin')
def staff_faq_delete():
    faq_id = _form_int('faq_id')
    if faq_id:
        deleted = None
        with get_db() as db:
            prev = db.execute('SELECT question, answer FROM faqs WHERE id = ?', (faq_id,)).fetchone()
            if prev:
                deleted = (prev['question'], prev['answer'])
                db.execute('DELETE FROM faqs WHERE id = ?', (faq_id,))
        if deleted is not None:
            refresh_knowledge()
            record_staff_audit(
                'faq_delete', f'FAQ #{faq_id}',
                f'Q: {deleted[0]}\nA: {deleted[1]}', '',
                {'kind': 'faq_delete', 'question': deleted[0], 'answer': deleted[1]},
            )
    return redirect(url_for('main.staff_page', flash='FAQ deleted.'))


def _dismiss(table):
    row_id = _form_int('row_id')
    if row_id:
        with get_db() as db:
            db.execute(f'DELETE FROM {table} WHERE id = ?', (row_id,))
    return redirect(url_for('main.staff_page', flash='Dismissed.'))


@bp.route('/staff/unanswered/dismiss', methods=['POST'])
@approved_required('staff', 'admin')
def staff_unanswered_dismiss():
    return _dismiss('unanswered')


@bp.route('/staff/feedback/dismiss', methods=['POST'])
@approved_required('staff', 'admin')
def staff_feedback_dismiss():
    return _dismiss('feedback')


def _render_daily_svg(days_data):
    total = sum(d['questions'] for d in days_data)
    if total == 0:
        return '<p class="empty">No chat questions recorded in the last 14 days yet.</p>'

    max_q = max(max(d['questions'] for d in days_data), 4)
    chart_h, bar_w, step = 150, 24, 44
    pad_l, pad_t, pad_b = 36, 16, 34
    width = pad_l + len(days_data) * step + 12
    height = pad_t + chart_h + pad_b

    parts = [
        f'<div class="chart-scroll"><svg class="analytics-svg" viewBox="0 0 {width} {height}" '
        f'role="img" aria-label="Daily chat questions over the last 14 days ({total} total)">'
    ]
    for frac in (0.0, 0.5, 1.0):
        y = pad_t + round(chart_h * (1.0 - frac))
        parts.append(
            f'<line class="svg-grid" x1="{pad_l}" y1="{y}" x2="{width - 8}" y2="{y}" stroke-width="1"/>'
            f'<text class="svg-axis" x="{pad_l - 6}" y="{y + 4}" text-anchor="end" font-size="10">{round(max_q * frac)}</text>'
        )

    base_y = pad_t + chart_h
    for i, d in enumerate(days_data):
        x = pad_l + i * step + 10
        ans_h = round((d['answered'] / max_q) * chart_h) if d['answered'] else 0
        unans_h = round((d['unanswered'] / max_q) * chart_h) if d['unanswered'] else 0
        tip = html.escape(f"{d['day']}: {d['answered']} answered, {d['unanswered']} unanswered")
        parts.append(f'<g><title>{tip}</title>')
        if ans_h > 0:
            parts.append(f'<rect class="svg-bar-ans" x="{x}" y="{base_y - ans_h}" width="{bar_w}" height="{ans_h}" rx="3"/>')
        if unans_h > 0:
            parts.append(f'<rect class="svg-bar-unans" x="{x}" y="{base_y - ans_h - unans_h}" width="{bar_w}" height="{unans_h}" rx="3"/>')
        parts.append(
            f'<text class="svg-axis" x="{x + bar_w // 2}" y="{base_y + 18}" text-anchor="middle" font-size="10">'
            f'{html.escape(d["day"][5:].replace("-", "/"))}</text></g>'
        )

    parts.append(
        '</svg></div>'
        '<div class="chart-legend">'
        '<span><i class="legend-dot legend-blue"></i>Answered from campus knowledge</span>'
        '<span><i class="legend-dot legend-amber"></i>Could not answer</span>'
        '</div>'
    )
    return ''.join(parts)


@bp.route('/analytics')
@approved_required('staff', 'admin')
def analytics_page():
    user = current_user()
    d_today, d_7, d_14, d_30 = today(), _day_offset(6), _day_offset(13), _day_offset(29)

    with get_db() as db:
        dau_students = db.execute(
            'SELECT COUNT(*) FROM analytics_active WHERE day = ? AND is_student = 1', (d_today,)
        ).fetchone()[0]
        wau_students = db.execute(
            'SELECT COUNT(DISTINCT anon_token) FROM analytics_active WHERE day >= ? AND is_student = 1', (d_7,)
        ).fetchone()[0]
        mau_students = db.execute(
            'SELECT COUNT(DISTINCT anon_token) FROM analytics_active WHERE day >= ? AND is_student = 1', (d_30,)
        ).fetchone()[0]
        mau_staff = db.execute(
            'SELECT COUNT(DISTINCT anon_token) FROM analytics_active WHERE day >= ? AND is_student = 0', (d_30,)
        ).fetchone()[0]

        totals_30 = db.execute("""
            SELECT COALESCE(SUM(questions), 0),
                   COALESCE(SUM(answered), 0),
                   COALESCE(SUM(unanswered), 0),
                   COALESCE(SUM(busy_hits), 0),
                   COALESCE(SUM(latency_ms), 0)
            FROM analytics_daily WHERE day >= ?
        """, (d_30,)).fetchone()
        q_30, ans_30, unans_30, busy_30, lat_30 = [int(v) for v in totals_30]

        good_30, bad_30 = db.execute(
            'SELECT COALESCE(SUM(helpful = 1), 0), COALESCE(SUM(helpful = 0), 0) FROM feedback WHERE day >= ?',
            (d_30,),
        ).fetchone()
        good_30, bad_30 = int(good_30 or 0), int(bad_30 or 0)

        daily_rows = {
            r['day']: dict(r)
            for r in db.execute('SELECT * FROM analytics_daily WHERE day >= ?', (d_14,)).fetchall()
        }
        topics_30 = db.execute("""
            SELECT topic, SUM(asks) AS total FROM analytics_topics
            WHERE day >= ? GROUP BY topic ORDER BY total DESC, topic ASC
        """, (d_30,)).fetchall()

        account_counts = None
        if user['role'] == 'admin':
            account_counts = db.execute("""
                SELECT COALESCE(SUM(role = 'student' AND status = 'approved'), 0),
                       COALESCE(SUM(role = 'staff' AND status = 'approved'), 0),
                       COALESCE(SUM(role = 'admin' AND status = 'approved'), 0),
                       COALESCE(SUM(status = 'pending'), 0)
                FROM users
            """).fetchone()

    days_14 = [
        {
            'day': (d_iso := _day_offset(back)),
            'questions': int(daily_rows.get(d_iso, {}).get('questions', 0)),
            'answered': int(daily_rows.get(d_iso, {}).get('answered', 0)),
            'unanswered': int(daily_rows.get(d_iso, {}).get('unanswered', 0)),
        }
        for back in range(13, -1, -1)
    ]

    answer_rate = f'{round(100 * ans_30 / q_30)}%' if q_30 else '—'
    rated_total = good_30 + bad_30
    helpful_rate = f'{round(100 * good_30 / rated_total)}%' if rated_total else '—'
    avg_sec = f'{(lat_30 / q_30) / 1000:.2f}s' if q_30 else '—'
    staff_sub = f' (+{mau_staff} staff/admin)' if mau_staff else ''

    kpis_html = (
        '<div class="kpi-grid">'
        '<div class="kpi-card">'
        f'<div class="kpi-value">{mau_students}</div>'
        '<div class="kpi-label">Active students (30 days)</div>'
        f'<div class="kpi-sub">Today: {dau_students} &middot; Last 7d: {wau_students}{html.escape(staff_sub)}</div>'
        '</div>'
        '<div class="kpi-card">'
        f'<div class="kpi-value">{q_30}</div>'
        '<div class="kpi-label">Questions asked (30 days)</div>'
        f'<div class="kpi-sub">Answered rate: {answer_rate} ({ans_30} answered, {unans_30} unanswered)</div>'
        '</div>'
        '<div class="kpi-card">'
        f'<div class="kpi-value">{helpful_rate}</div>'
        '<div class="kpi-label">Helpful rating (30 days)</div>'
        f'<div class="kpi-sub">{good_30} helpful &middot; {bad_30} not helpful</div>'
        '</div>'
        '<div class="kpi-card">'
        f'<div class="kpi-value">{avg_sec}</div>'
        '<div class="kpi-label">Avg response time</div>'
        f'<div class="kpi-sub">Busy queue rejections (503): {busy_30}</div>'
        '</div>'
        '</div>'
    )

    if topics_30:
        topic_sum = sum(int(r['total']) for r in topics_30) or 1
        t_rows = []
        for r in topics_30:
            count = int(r['total'])
            pct = round(100 * count / topic_sum)
            label = _TOPIC_LABELS.get(r['topic'], r['topic'])
            t_rows.append(
                '<div class="topic-row">'
                '<div class="topic-head">'
                f'<span class="topic-name">{html.escape(label)}</span>'
                f'<span class="topic-stat">{count} ({pct}%)</span>'
                '</div>'
                f'<div class="topic-track"><div class="topic-fill" style="width:{max(pct, 2)}%;"></div></div>'
                '</div>'
            )
        topics_html = '<div class="topic-card">' + ''.join(t_rows) + '</div>'
    else:
        topics_html = '<p class="empty">No topic data yet — ask a few questions in Chat to populate this breakdown.</p>'

    accounts_section = ''
    if account_counts is not None:
        n_stu, n_stf, n_adm, n_pend = [int(x) for x in account_counts]
        accounts_section = (
            '<h2>Registered accounts</h2>'
            '<div class="kpi-grid">'
            f'<div class="kpi-card"><div class="kpi-value">{n_stu}</div><div class="kpi-label">Approved students</div></div>'
            f'<div class="kpi-card"><div class="kpi-value">{n_stf}</div><div class="kpi-label">Approved staff</div></div>'
            f'<div class="kpi-card"><div class="kpi-value">{n_adm}</div><div class="kpi-label">Admins</div></div>'
            f'<div class="kpi-card"><div class="kpi-value">{n_pend}</div><div class="kpi-label">Pending approval</div></div>'
            '</div>'
        )

    admin_link = _nav_link('/admin', 'users', 'Approve users') if user['role'] == 'admin' else ''
    return (
        read_html('analytics.html')
        .replace('__ADMIN_LINK__', admin_link)
        .replace('__KPIS__', kpis_html)
        .replace('__DAILY_CHART__', _render_daily_svg(days_14))
        .replace('__TOPICS__', topics_html)
        .replace('__ACCOUNTS_SUMMARY__', accounts_section)
    )


@bp.route('/')
@approved_required('student', 'staff', 'admin')
def index():
    return read_html('index.html').replace('__ROLE_NAV__', role_nav(current_user()))


def _static_asset(filename):
    return send_from_directory(ROOT, filename, max_age=0 if not IS_PRODUCTION else None)


@bp.route('/csubot.css')
def stylesheet():
    return _static_asset('csubot.css')


@bp.route('/panel.css')
def panel_stylesheet():
    return _static_asset('panel.css')


@bp.route('/csubot.js')
def script():
    return _static_asset('csubot.js')


@bp.route('/session-history.js')
def chat_session_script():
    return _static_asset('session-history.js')


@bp.route('/theme.js')
def theme_script():
    return _static_asset('theme.js')


def trim_history(messages, system_prompt):
    """Keep the newest chat turns that fit inside NUM_CTX alongside system_prompt."""
    budget = NUM_CTX - ANSWER_TOKENS - estimate_tokens(system_prompt)
    kept, used = [], 0
    for m in reversed(messages):
        cost = estimate_tokens(m['content']) + 8
        if kept and used + cost > budget:
            break
        kept.append(m)
        used += cost
    kept.reverse()
    while len(kept) > 1 and kept[0]['role'] == 'assistant':
        kept.pop(0)
    return kept


_chat_slots = threading.BoundedSemaphore(CHAT_SLOTS)


def _take_chat_slot():
    if not _chat_slots.acquire(blocking=False):
        return None
    freed = threading.Lock()

    def release():
        if freed.acquire(blocking=False):
            _chat_slots.release()

    return release


def _one_line_reply(text, **extra):
    line = {'message': {'role': 'assistant', 'content': text}, 'done': True, **extra}
    return Response(json.dumps(line) + '\n', content_type='application/x-ndjson')


def _answer_text(raw):
    parts = []
    for line in raw.splitlines():
        try:
            parts.append(json.loads(line)['message']['content'])
        except (ValueError, KeyError, TypeError):
            continue
    return ''.join(parts)


_SPELL_FIX_PROMPT = (
    'Fix ONLY spelling errors and texting abbreviations in the student question below, '
    'keeping the exact same meaning and language (English or Spanish).\n'
    'Rules:\n'
    '- Reply with ONLY the corrected question on one line. No quotes, no explanation, do not answer it.\n'
    '- NEVER alter CSUB acronyms or campus names: CSUB, myCSUB, MyID, NetID, GWAR, CAEN, CECE, '
    'CADAA, FAFSA, WSCUC, WUE, Stiern, Donahoe, Rowdy, RunnerPass, eduroam, LibCal, Parchment, '
    'Handshake, BankMobile, CalFresh.'
)


def fix_query_spelling(query):
    """`query` with its spelling corrected, or None when there is no usable correction."""
    text = ' '.join((query or '').split())
    if not text or len(text) > SPELL_FIX_MAX_CHARS:
        return None
    # Leave room for the whole question to come back. The context size matches
    # the chat call because Ollama can reload a model when that size changes.
    line = _ollama_complete(_SPELL_FIX_PROMPT, text, num_ctx=NUM_CTX,
                            num_predict=2 * estimate_tokens(text) + 20, timeout=10)
    return line[:MAX_MSG_LEN] if line else None


def _max_len(role):
    return MAX_MSG_LEN if role == 'user' else MAX_REPLY_LEN


def parse_chat_messages(body):
    """(messages, None) for a well-formed /chat body, otherwise (None, error response).

    Nothing is repaired: one bad item refuses the whole request.
    """
    if not isinstance(body, dict) or not isinstance(body.get('messages'), list):
        return None, api_error(400, 'Invalid request.')
    items = body['messages']
    if not items:
        return None, api_error(400, 'No valid messages.')
    if len(items) > MAX_MESSAGES:
        return None, api_error(413, f'Too many messages. Send at most {MAX_MESSAGES}.', 'too_many_messages')

    messages = []
    for m in items:
        if not isinstance(m, dict) or not isinstance(m.get('content'), str):
            return None, api_error(400, 'Each message needs a role and text content.', 'invalid_message')
        role = m.get('role')
        if not isinstance(role, str) or role not in ALLOWED_ROLES:
            return None, api_error(400, 'Message role must be "user" or "assistant".', 'invalid_role')
        if len(m['content']) > _max_len(role):
            return None, api_error(413, f'A {role} message is longer than {_max_len(role)} characters.',
                                   'message_too_long')
        # An accepted earlier answer is still shortened before it reaches the model, as before.
        messages.append({'role': role, 'content': m['content'][:MAX_MSG_LEN]})
    return messages, None


@bp.route('/chat', methods=['POST'])
@api_key_or_session
def chat():
    messages, invalid = parse_chat_messages(request.get_json(silent=True))
    if invalid:
        return invalid

    asked = []
    for m in messages:
        if m['role'] == 'user' and (not asked or asked[-1] != m['content']):
            asked.append(m['content'])
    user_query = asked[-1] if asked else ''
    prev_queries = asked[:-1] or None

    # Safety replies bypass rate limits, slot limits, the LLM, and telemetry.
    safety = safety_reply(user_query)
    if safety:
        return _one_line_reply(safety, safety=True)

    api_key = current_api_key()
    if api_key:
        limited = is_rate_limited(('apikey', api_key['id']), limit=API_RATE_LIMIT,
                                  window=API_RATE_WINDOW, shared=True)
    else:
        limited = is_rate_limited(('chat', session['user_id']))
    if limited:
        return api_error(429, 'Rate limit exceeded. Please wait before sending more messages.')

    unethical = unethical_reply(user_query)
    if unethical:
        return _one_line_reply(unethical, unethical=True)

    release_slot = _take_chat_slot()
    if release_slot is None:
        record_busy_hit()
        return api_error(503, 'CSUBot is answering several students right now. Try again in a few seconds.')

    system_prompt, sources = build_context(user_query, prev_queries)
    llm_messages = list(messages)

    # Correct the spelling before answering whenever a word is unfamiliar; the
    # corrected question is then the one that is looked up and answered.
    if (LLM_SPELL_FIX
            and has_unknown_words(user_query)
            and (requests.post is _REAL_REQUESTS_POST or getattr(requests.post, 'allow_spell_fix', False))):
        fixed_query = fix_query_spelling(user_query)
        if fixed_query and fixed_query.lower() != user_query.lower():
            safety = safety_reply(fixed_query)
            if safety:
                release_slot()
                return _one_line_reply(safety, safety=True)
            unethical = unethical_reply(fixed_query)
            if unethical:
                release_slot()
                return _one_line_reply(unethical, unethical=True)
            rescued_prompt, rescued_sources = build_context(fixed_query, prev_queries)
            if rescued_sources:
                system_prompt, sources = rescued_prompt, rescued_sources
                for i in range(len(llm_messages) - 1, -1, -1):
                    if llm_messages[i]['role'] == 'user':
                        llm_messages[i] = {'role': 'user', 'content': fixed_query}
                        break

    llm_messages = [{'role': 'system', 'content': system_prompt}] + trim_history(llm_messages, system_prompt)
    payload = {
        'model': DEFAULT_MODEL,
        'messages': llm_messages,
        'stream': True,
        'think': False,
        'keep_alive': '2h',
        'options': {'temperature': 0.2, 'num_ctx': NUM_CTX, 'num_predict': MAX_ANSWER_TOKENS},
    }

    user = None if api_key else current_user()
    uid = None if api_key else (user['id'] if user else session['user_id'])
    is_student = bool(user and user['role'] == 'student')
    top_topic = sources[0]['file'] if sources else ''
    started_at = time.perf_counter()

    def error_line(status, message, code=None):
        # The stream is already HTTP 200, so a failure is one line in the standard error shape.
        return (json.dumps(error_body(status, message, code)) + '\n').encode()

    def generate():
        streamed = []
        try:
            with requests.post(f'{OLLAMA_HOST}/api/chat', json=payload, stream=True, timeout=120) as res:
                res.raise_for_status()
                if sources:
                    yield (json.dumps({'sources': sources}) + '\n').encode()
                for chunk in res.iter_content(chunk_size=None):
                    if chunk:
                        streamed.append(chunk)
                        yield chunk
            reply = _answer_text(b''.join(streamed))
            note_unanswered(user_query, reply)
            record_chat_analytics(uid, is_student, reply, top_topic, int((time.perf_counter() - started_at) * 1000))
        except requests.exceptions.ConnectionError:
            yield error_line(502, 'Could not connect to AI engine.', 'upstream_unavailable')
        except requests.exceptions.Timeout:
            yield error_line(504, 'AI engine timed out.')
        except requests.exceptions.HTTPError as e:
            app.logger.warning('AI engine HTTP error: %s', e)
            yield error_line(502, 'AI engine returned an error.')
        except Exception:
            app.logger.exception('Unexpected error during /chat stream')
            yield error_line(500, 'An unexpected error occurred while generating the reply.')
        finally:
            release_slot()

    res = Response(stream_with_context(generate()), content_type='application/x-ndjson')
    res.call_on_close(release_slot)
    return res


@bp.route('/feedback', methods=['POST'])
@approved_required('student', 'staff', 'admin')
def feedback():
    body = request.get_json(silent=True)
    if not isinstance(body, dict) or not isinstance(body.get('helpful'), bool):
        return api_error(400, 'Invalid request.')
    if not isinstance(body.get('question'), str) or not isinstance(body.get('answer'), str):
        return api_error(400, 'Invalid request.')
    raw_q = body['question'].strip()
    raw_a = body['answer'].strip()
    if not raw_q or not raw_a:
        return api_error(400, 'Invalid request.')
    if len(raw_q) > _max_len('user') or len(raw_a) > _max_len('assistant'):
        return api_error(413, 'The question or answer is too long.', 'message_too_long')
    if safety_reply(raw_q) or unethical_reply(raw_q):
        return jsonify({'status': 'ok'})

    acct_email = session.get('email', '')
    helpful = body['helpful']
    question = '' if helpful else scrub(raw_q, 300, account_email=acct_email)
    answer = '' if helpful else scrub(raw_a, 1500, account_email=acct_email)
    if not helpful and (safety_reply(question) or unethical_reply(question)):
        return jsonify({'status': 'ok'})
    if is_rate_limited(('feedback', session['user_id'])):
        return api_error(429, 'Too many ratings. Please try again later.')

    day = today()
    with get_db() as db:
        cur = db.execute(
            'INSERT INTO feedback (helpful, question, answer, day) VALUES (?, ?, ?, ?)',
            (int(helpful), '', '', day),
        )
        feedback_id = cur.lastrowid
        db.execute(
            'DELETE FROM feedback WHERE id NOT IN (SELECT id FROM feedback ORDER BY id DESC LIMIT ?)',
            (FEEDBACK_KEPT,),
        )
    if not helpful and question:
        _schedule_topic_rewrite(question, acct_email, day, feedback_id, answer)
    return jsonify({'status': 'ok'})


@bp.route('/health', methods=['GET'])
def health():
    """Open to anyone, and probed by odin/proxy.php: says that the app is up and nothing more."""
    return jsonify({'status': 'ok'}), 200


@bp.route('/admin/health', methods=['GET'])
@approved_required('admin')
def admin_health():
    """For a signed-in admin: the model in use, and the address this request is seen
    as coming from (to check CSUBOT_TRUSTED_PROXIES behind NGINX and Odin)."""
    res = jsonify({'status': 'ok', 'model': DEFAULT_MODEL, 'client_ip': client_ip()})
    res.headers['Cache-Control'] = 'no-store'
    return res


app.register_blueprint(bp, url_prefix=APP_PREFIX or None)


if __name__ == '__main__':
    app.run(host=BIND_HOST, port=BIND_PORT, debug=False)
