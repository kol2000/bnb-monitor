import math
import hashlib
import gzip
import io
import hmac
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import threading
import time
from collections import defaultdict, deque
from contextlib import contextmanager
from decimal import Decimal, InvalidOperation
from urllib.error import HTTPError, URLError
from urllib.parse import urlparse
from urllib.request import Request, urlopen, build_opener, ProxyHandler, HTTPRedirectHandler

from flask import Flask, jsonify, request, session, render_template
from werkzeug.security import generate_password_hash, check_password_hash
from prices import usd, SOURCE
from email_notifications import DEFAULTS as EMAIL_DEFAULTS, validate_settings, send_email, EmailError
from email.utils import make_msgid
import withdrawals
import swaps
import mexc
import binance
import exchanges
import exchange_usdt
import wallet_generator
import operations

DATA = Path(os.environ.get('DATA_DIR', '/data'))
DATA.mkdir(parents=True, exist_ok=True)
DB = DATA / 'monitor.db'
DEFAULTS = {'interval': 30, 'rpc_success_delay': 0.2, 'threshold': '0.00000001', 'telegram_enabled': False,
            'telegram_token': '', 'telegram_chat': '',
            'rpc_urls': ['https://bsc-dataseed-public.bnbchain.org'],
            'sheets_enabled': False, 'sheets_id': '', 'sheets_tab': 'Кошельки',
            'telegram_digest': False, 'sheets_interval': 300, 'usdt_enabled': True, 'usdt_threshold': '0.01'}

USDT_CONTRACT = '0x55d398326f99059ff775485246999027b3197955'
ASSET_FIELDS = {'BNB': ('balance', 'block', 'checked', 'error'),
                'USDT': ('usdt_balance', 'usdt_block', 'usdt_checked', 'usdt_error')}

DEFAULTS.update(EMAIL_DEFAULTS)
DEFAULTS.update(withdrawals.DEFAULTS)

@contextmanager
def db():
    conn = sqlite3.connect(DB, timeout=30)
    conn.row_factory = sqlite3.Row
    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

def init_db():
    with db() as c:
        c.execute('PRAGMA journal_mode=WAL')
        c.executescript('''
        CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS wallets (
            id INTEGER PRIMARY KEY AUTOINCREMENT, address TEXT UNIQUE NOT NULL, name TEXT NOT NULL,
            notify INTEGER NOT NULL DEFAULT 1, balance TEXT, block INTEGER,
            checked REAL, error TEXT);
        CREATE TABLE IF NOT EXISTS events (
            id INTEGER PRIMARY KEY, wallet_id INTEGER NOT NULL, address TEXT NOT NULL,
            name TEXT NOT NULL, old TEXT NOT NULL, new TEXT NOT NULL, delta TEXT NOT NULL,
            block INTEGER NOT NULL, created REAL NOT NULL, delivery TEXT NOT NULL,
            attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
            delivery_error TEXT, chat TEXT NOT NULL DEFAULT '',
            UNIQUE(wallet_id, block));
        CREATE TABLE IF NOT EXISTS email_outbox (
            event_id INTEGER PRIMARY KEY, recipient TEXT NOT NULL, sender TEXT NOT NULL,
            delivery TEXT NOT NULL DEFAULT 'pending', attempts INTEGER NOT NULL DEFAULT 0,
            retry_at REAL NOT NULL DEFAULT 0, delivery_error TEXT, message_id TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS email_delivery ON email_outbox(delivery, retry_at);
        CREATE TABLE IF NOT EXISTS status (key TEXT PRIMARY KEY, value TEXT NOT NULL);
        CREATE INDEX IF NOT EXISTS event_delivery ON events(delivery, retry_at);
        ''')
        swaps.schema(c)
        withdrawals.schema(c)
        mexc.schema(c)
        binance.schema(c)
        exchanges.schema(c)
        exchange_usdt.schema(c)
        wallet_generator.schema(c)
        operations.schema(c)
        c.execute('BEGIN IMMEDIATE')
        columns = {r['name'] for r in c.execute('PRAGMA table_info(wallets)')}
        for name, kind in [('usdt_balance', 'TEXT'), ('usdt_block', 'INTEGER'),
                           ('usdt_checked', 'REAL'), ('usdt_error', 'TEXT')]:
            if name not in columns:
                c.execute(f'ALTER TABLE wallets ADD COLUMN {name} {kind}')
        if 'asset' not in {r['name'] for r in c.execute('PRAGMA table_info(events)')}:
            c.execute("""CREATE TABLE events_assets (
                id INTEGER PRIMARY KEY, wallet_id INTEGER NOT NULL, address TEXT NOT NULL,
                name TEXT NOT NULL, old TEXT NOT NULL, new TEXT NOT NULL, delta TEXT NOT NULL,
                block INTEGER NOT NULL, created REAL NOT NULL, delivery TEXT NOT NULL,
                attempts INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0,
                delivery_error TEXT, chat TEXT NOT NULL DEFAULT '',
                asset TEXT NOT NULL DEFAULT 'BNB', UNIQUE(wallet_id, block, asset))""")
            c.execute("INSERT INTO events_assets SELECT *, 'BNB' FROM events")
            c.execute('DROP TABLE events')
            c.execute('ALTER TABLE events_assets RENAME TO events')
            c.execute('CREATE INDEX event_delivery ON events(delivery, retry_at)')
        withdrawals.migrate_destinations(c)
        withdrawals.activate_binance(c)
        for k, v in DEFAULTS.items():
            c.execute('INSERT OR IGNORE INTO settings VALUES (?,?)', (k, json.dumps(v)))
    os.chmod(DB, 0o600)

def settings():
    with db() as c:
        return {r['key']: json.loads(r['value']) for r in c.execute('SELECT * FROM settings')}

def set_status(**values):
    with db() as c:
        for k, v in values.items():
            c.execute('INSERT OR REPLACE INTO status VALUES (?,?)', (k, json.dumps(v)))

def bnb(wei):
    n = int(wei)
    sign = '-' if n < 0 else ''
    n = abs(n)
    whole, part = divmod(n, 10**18)
    return sign + str(whole) + (('.' + f'{part:018d}'.rstrip('0')) if part else '')

def threshold_wei(value):
    try:
        n = Decimal(str(value))
        if not n.is_finite() or n < 0 or n > 10**9 or n.as_tuple().exponent < -18:
            raise ValueError()
        return int(n * 10**18)
    except (InvalidOperation, ValueError):
        raise ValueError('Порог: положительное число или 0, максимум 18 знаков после точки.')

class RemoteError(Exception):
    pass

class TelegramNoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class TelegramProxy(ProxyHandler):
    # Explicit Telegram route must not be bypassed by NO_PROXY from the environment.
    def proxy_open(self, req, proxy, type):
        req.set_proxy(urlparse(proxy).netloc, 'http')
        return None


def telegram_opener():
    proxy = os.environ.get('TELEGRAM_PROXY_URL', '').strip()
    if not proxy:
        return build_opener(ProxyHandler({}), TelegramNoRedirect())
    try:
        parsed = urlparse(proxy)
        if (parsed.scheme != 'http' or not parsed.hostname or not parsed.port
                or parsed.username is not None or parsed.password is not None
                or parsed.path not in ('', '/') or parsed.query or parsed.fragment
                or any(c.isspace() for c in proxy)):
            raise ValueError()
    except ValueError:
        raise RemoteError('Неверный TELEGRAM_PROXY_URL: нужен http://IP:порт без логина и пароля.') from None
    return build_opener(TelegramProxy({'https': proxy}), TelegramNoRedirect())


from contextvars import ContextVar

# Local to one monitoring call, never changes submission or signing RPC.
_read_timeout = ContextVar('monitor_read_timeout', default=30)


def monitor_rpc(url, method, params):
    if method not in ('eth_chainId', 'eth_getBlockByNumber', 'eth_getBalance', 'eth_call'):
        raise ValueError('Недопустимый метод мониторинга')
    token = _read_timeout.set(5)
    try:
        return rpc(url, method, params)
    finally:
        _read_timeout.reset(token)


def post_json(url, payload):
    # Never return raw network exceptions: URLs may contain API keys or bot tokens.
    try:
        req = Request(url, data=json.dumps(payload).encode(),
                      headers={'Content-Type': 'application/json', 'User-Agent': 'BNB-Monitor/1.0', 'Accept-Encoding':'gzip'})
        open_request = telegram_opener().open if urlparse(url).hostname == 'api.telegram.org' else urlopen
        with open_request(req, timeout=_read_timeout.get() if payload.get('jsonrpc') == '2.0' else 12) as r:
            raw = r.read(2_000_001)
            encoding = r.headers.get('Content-Encoding', '').lower()
        if len(raw) > 2_000_000:
            raise ValueError()
        if encoding == 'gzip':
            with gzip.GzipFile(fileobj=io.BytesIO(raw)) as compressed:
                raw = compressed.read(2_000_001)
            if len(raw) > 2_000_000:
                raise ValueError()
        return json.loads(raw)
    except RemoteError:
        raise
    except HTTPError as exc:
        raise RemoteError(f'Сервис вернул HTTP {exc.code}.') from None
    except TimeoutError:
        raise RemoteError('Тайм-аут подключения к сервису.') from None
    except URLError as exc:
        raise RemoteError('Ошибка соединения: '+type(exc.reason).__name__) from None
    except Exception:
        raise RemoteError('Сервис вернул неверный или неполный ответ.') from None

def rpc(url, method, params):
    r = post_json(url, {'jsonrpc': '2.0', 'id': 1, 'method': method, 'params': params})
    if not isinstance(r, dict) or r.get('error') or 'result' not in r:
        raise RemoteError('Ошибка RPC. Проверьте endpoint, лимит и поддержку finalized.')
    return r['result']

def telegram(s, text, chat=None, html_format=False):
    if not re.fullmatch(r'\d+:[A-Za-z0-9_-]{20,}', s['telegram_token']):
        raise RemoteError('Токен Telegram не настроен.')
    if not s['telegram_chat']:
        raise RemoteError('Chat ID не настроен.')
    payload = {'chat_id': chat or s['telegram_chat'], 'text': text,
               'link_preview_options': {'is_disabled': True}}
    if html_format:
        payload['parse_mode'] = 'HTML'
    r = post_json('https://api.telegram.org/bot' + s['telegram_token'] + '/sendMessage', payload)
    if not isinstance(r, dict) or not r.get('ok'):
        raise RemoteError('Telegram отклонил сообщение. Проверьте токен, Chat ID и /start.')

def token_uint(raw):
    if not isinstance(raw, str) or not re.fullmatch(r'0x[0-9a-fA-F]{64}', raw):
        raise RemoteError('USDT: некорректный ответ контракта (нужен uint256).')
    return int(raw, 16)

def usdt_decimals(call, url, block='finalized'):
    decimals = token_uint(call(url, 'eth_call', [{'to': USDT_CONTRACT, 'data': '0x313ce567'}, block]))
    if decimals != 18:
        raise RemoteError('USDT: контракт вернул неожиданное число decimals. Проверка остановлена.')

def usdt_balance(call, url, address, block):
    if not re.fullmatch(r'0x[0-9a-fA-F]{40}', address):
        raise ValueError('Некорректный адрес кошелька.')
    data = '0x70a08231' + address[2:].lower().zfill(64)
    return token_uint(call(url, 'eth_call', [{'to': USDT_CONTRACT, 'data': data}, block]))

def record_balance(wallet_id, amount, block, cfg, asset='BNB'):
    if asset not in ASSET_FIELDS:
        raise ValueError('Неизвестный актив.')
    balance_col, block_col, checked_col, error_col = ASSET_FIELDS[asset]
    if not isinstance(amount, int) or amount < 0 or amount >= 2**256:
        raise RemoteError('Некорректный баланс RPC.')
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        w = c.execute('SELECT * FROM wallets WHERE id=?', (wallet_id,)).fetchone()
        if not w or (w[block_col] is not None and block < w[block_col]):
            return
        if block == w[block_col]:
            c.execute(f'UPDATE wallets SET {checked_col}=?,{error_col}=NULL WHERE id=?', (time.time(), wallet_id))
            return
        now = time.time()
        if w[balance_col] is not None and int(w[balance_col]) != amount:
            delta = amount - int(w[balance_col])
            threshold = cfg['threshold'] if asset == 'BNB' else cfg['usdt_threshold']
            eligible = delta > 0 and delta >= threshold_wei(threshold) and w['notify']
            send = eligible and cfg['telegram_enabled']
            event = c.execute("""INSERT INTO events(wallet_id,address,name,old,new,delta,block,created,delivery,chat,asset)
                         VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                      (w['id'], w['address'], w['name'], w[balance_col], str(amount), str(delta),
                       block, now, 'pending' if send else 'off', cfg['telegram_chat'] if send else '', asset))
            if eligible and cfg.get('email_enabled'):
                c.execute('INSERT INTO email_outbox(event_id,recipient,sender,message_id) VALUES (?,?,?,?)',
                          (event.lastrowid, cfg['email_to'], cfg['email_from'], make_msgid()))
        c.execute(f'UPDATE wallets SET {balance_col}=?,{block_col}=?,{checked_col}=?,{error_col}=NULL WHERE id=?',
                  (str(amount), block, now, wallet_id))

init_db()
app = Flask(__name__)
password = os.environ.get('ADMIN_PASSWORD', '')
secret = os.environ.get('SECRET_KEY', '')
if len(password) < 12 or len(secret) < 32:
    raise RuntimeError('Сначала выполните python3 setup.py: нужны ADMIN_PASSWORD и SECRET_KEY.')
PASSWORD_HASH = generate_password_hash(password)
app.config.update(SECRET_KEY=secret, MAX_CONTENT_LENGTH=65536,
                  SESSION_COOKIE_HTTPONLY=True, SESSION_COOKIE_SAMESITE='Strict',
                  SESSION_COOKIE_SECURE=os.environ.get('COOKIE_SECURE') == '1',
                  PERMANENT_SESSION_LIFETIME=90 * 24 * 60 * 60,
                  SESSION_REFRESH_EACH_REQUEST=True)
attempts = defaultdict(deque)
attempt_lock = threading.Lock()

@app.before_request
def protect():
    if request.path.startswith('/api/'):
        if request.method != 'GET':
            token = request.headers.get('X-CSRF-Token', '')
            if not token or not hmac.compare_digest(token, session.get('csrf', '')):
                return jsonify(error='Сессия устарела. Обновите страницу.'), 403
        if request.path not in ('/api/session', '/api/login') and not session.get('auth'):
            return jsonify(error='Необходим вход.'), 401

@app.after_request
def headers(response):
    response.headers['Cache-Control'] = 'no-store'
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['X-Frame-Options'] = 'DENY'
    response.headers['Referrer-Policy'] = 'no-referrer'
    response.headers['Content-Security-Policy'] = "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; form-action 'self'"
    return response

@app.errorhandler(ValueError)
def invalid(exc):
    return jsonify(error=str(exc)), 400

@app.errorhandler(RemoteError)
def remote_error(exc):
    return jsonify(error=str(exc)), 502

@app.get('/healthz')
def health():
    return {'ok': True}

@app.get('/')
def index():
    return render_template('index.html')

@app.get('/api/session')
def auth_state():
    if 'csrf' not in session:
        session['csrf'] = secrets.token_hex(32)
    return {'authenticated': bool(session.get('auth')), 'csrf': session['csrf']}

@app.post('/api/login')
def login():
    key = request.remote_addr
    with attempt_lock:
        now = time.time()
        for ip in list(attempts):
            if not attempts[ip] or attempts[ip][-1] < now - 300:
                del attempts[ip]
        q = attempts[key]
        while q and q[0] < now - 300:
            q.popleft()
        if len(q) >= 10:
            return jsonify(error='Слишком много попыток. Подождите 5 минут.'), 429
        q.append(now)
    supplied = request.get_json().get('password', '')
    if not isinstance(supplied, str) or not check_password_hash(PASSWORD_HASH, supplied):
        return jsonify(error='Неверный пароль.'), 401
    with attempt_lock:
        attempts.pop(key, None)
    session.clear()
    session.update(auth=True, csrf=secrets.token_hex(32))
    session.permanent = True
    return {'csrf': session['csrf']}

@app.post('/api/logout')
def logout():
    session.clear()
    return {'ok': True}

@app.get('/api/state')
def state():
    cfg = settings()
    cfg['telegram_token_set'] = bool(cfg.pop('telegram_token'))
    cfg['smtp_password_set'] = bool(cfg.pop('smtp_password', ''))
    cfg['google_key_set'] = (DATA / 'google-service-account.json').is_file()
    with db() as c:
        wallets = [dict(r) for r in c.execute('SELECT * FROM wallets ORDER BY id DESC')]
        active_withdrawals = withdrawals.wallet_statuses(c)
        events = [dict(r) for r in c.execute('''SELECT e.*, COALESCE(m.delivery, 'off') AS email_delivery,
                    m.attempts AS email_attempts, m.delivery_error AS email_error
                    FROM events e LEFT JOIN email_outbox m ON m.event_id=e.id ORDER BY e.id DESC LIMIT 200''')]
        status = {r['key']: json.loads(r['value']) for r in c.execute('SELECT * FROM status')}
    price = status.get('bnb_usd')
    price_at = status.get('price_at')
    price_stale = not price_at or time.time() - price_at > 900
    fresh_after = max(180, cfg['interval'] * 2 + status.get('last_cycle_duration', 0))
    audit = status.get('seed_audit', {})
    same_source = audit.get('source') == {k:cfg[k] for k in ('sheets_enabled','sheets_id','sheets_tab')}
    audited = {r['address']: r for r in audit.get('results', []) if r.get('ok')} if same_source else {}
    for a in list(audited.values()):
        if a.get('account_number') == 1 and a.get('related'):
            audited.setdefault(a['related'], {'account_number':2, 'related':a['address']})
    health = {'fresh': 0, 'stale': 0, 'errors': 0, 'unchecked': 0}
    for w in wallets:
        a = audited.get(w['address'], {})
        w['account_number'], w['related_address'] = a.get('account_number'), a.get('related')
        stamps = [w['checked']] + ([w['usdt_checked']] if cfg['usdt_enabled'] else [])
        w['stale'] = any(not t or time.time()-t > fresh_after for t in stamps)
        health['unchecked'] += any(not t for t in stamps)
        health['errors'] += bool(w['error'] or (cfg['usdt_enabled'] and w['usdt_error']))
        health['stale' if w['stale'] else 'fresh'] += 1
        w['bnb'] = bnb(w['balance']) if w['balance'] is not None else None
        w['usd'] = usd(w['balance'], price)
        w['bnb_at_least_dollar'] = bool(w['balance'] is not None and price and Decimal(w['balance']) * Decimal(str(price)) >= Decimal(10)**18)
        w['usdt'] = bnb(w['usdt_balance']) if w['usdt_balance'] is not None else None
    for e in events:
        e.update(delta_bnb=bnb(e['delta']), new_bnb=bnb(e['new']))
        e.pop('chat', None)
    total = sum(int(w['balance']) for w in wallets if w['balance'] is not None)
    return {'active_withdrawals': active_withdrawals, 'health': health, 'wallets': wallets, 'events': events, 'settings': cfg, 'status': status, 'total': bnb(total),
            'total_usdt': bnb(sum(int(w['usdt_balance']) for w in wallets if w['usdt_balance'] is not None)),
            'total_usd': usd(total, price), 'price': {'bnb_usd': price, 'updated': price_at,
            'stale': price_stale, 'error': status.get('price_error'), 'source': SOURCE}}

@app.get('/api/archive-preview')
def archive_preview_state():
    # Preview only: never change a wallet's monitoring or archival status.
    import archive_preview
    from archive_budget import snapshot
    items = archive_preview.report()
    with db() as c:
        total = c.execute('SELECT COUNT(*) FROM wallets').fetchone()[0]
        tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        budget = snapshot(c)
        attempts = {}
        observed = {}
        history = []
        if 'archive_auto_attempts' in tables:
            attempts = {(r['wallet_id'],r['address']):r for r in c.execute('SELECT * FROM archive_auto_attempts')}
        if 'archive_observed' in tables:
            observed = {(r['wallet_id'],r['address']):r['since'] for r in c.execute('SELECT * FROM archive_observed')}
        if 'archived_wallet_records' in tables:
            history = [dict(r) for r in c.execute("""SELECT address,created FROM archived_wallet_records
                        ORDER BY created DESC LIMIT 50""")]
    for item in items:
        key = (item['id'],item['address'])
        attempt = attempts.get(key)
        item['since'] = observed.get(key)
        if item['decision']=='candidate' and attempt:
            item['result'] = attempt['result']
            item['verified_at'] = attempt['checked']
            item['next_check'] = attempt['checked'] + 7*86400
        elif item['decision'] in ('active','unknown') and item['checked_at']:
            item['next_check'] = item['checked_at'] + 7*86400
    return {
        'budget':budget, 'history':history, 'now':time.time(),
        'items': items, 'total': total, 'checked': sum(r['decision']!='scanning' for r in items),
        'candidates': sum(item['decision'] == 'candidate' for item in items),
        'unknown': sum(item['decision'] == 'unknown' for item in items),
        'mode': 'preview-only'
    }


@app.get('/api/wallets/<int:wid>')
def wallet_detail(wid):
    current = state()
    wallet = next((w for w in current['wallets'] if w['id'] == wid), None)
    if not wallet:
        return jsonify(error='Кошелёк не найден.'), 404
    with db() as c:
        events = [dict(r) for r in c.execute("""SELECT e.id,e.created,e.asset,e.delta,e.new,e.delivery,e.attempts,
             e.delivery_error,COALESCE(m.delivery,'off') email_delivery,m.delivery_error email_error
             FROM events e LEFT JOIN email_outbox m ON m.event_id=e.id
             WHERE e.wallet_id=? ORDER BY e.id DESC LIMIT 100""", (wid,))]
        transfers = [withdrawals.public(r) for r in c.execute(
            "SELECT * FROM withdrawals WHERE wallet_id=? AND state!='preview' ORDER BY created DESC LIMIT 50", (wid,))]
    for e in events:
        e['delta_bnb'], e['new_bnb'] = bnb(e['delta']), bnb(e['new'])
    return {'wallet': wallet, 'events': events, 'transfers': transfers}


@app.post('/api/wallets')
def add_wallets():
    data = request.get_json()
    rows = data.get('wallets', [])
    if not isinstance(rows, list) or not 1 <= len(rows) <= 200:
        raise ValueError('Добавьте от 1 до 200 адресов за один раз.')
    valid = []
    for r in rows:
        address = str(r.get('address', '')).strip()
        name = str(r.get('name', '')).strip()[:80]
        if not re.fullmatch(r'0x[0-9a-fA-F]{40}', address):
            raise ValueError('Неверный адрес BSC: нужен 0x и 40 шестнадцатеричных символов.')
        valid.append((address.lower(), name or address[:8]))
    added = 0
    with db() as c:
        if c.execute('SELECT COUNT(*) FROM wallets').fetchone()[0] + len(valid) > 500:
            raise ValueError('Лимит этой версии — 500 адресов. Для большого списка нужен RPC с достаточной квотой.')
        for row in valid:
            added += c.execute('INSERT OR IGNORE INTO wallets(address,name) VALUES (?,?)', row).rowcount
    return {'added': added}

@app.post('/api/wallets/<int:wid>')
def edit_wallet(wid):
    data = request.get_json()
    with db() as c:
        if 'name' in data:
            name = str(data['name']).strip()
            if not 1 <= len(name) <= 80:
                raise ValueError('Название: 1–80 символов.')
            c.execute('UPDATE wallets SET name=? WHERE id=?', (name, wid))
        if 'notify' in data:
            if type(data['notify']) is not bool:
                raise ValueError('Неверное значение уведомлений.')
            c.execute('UPDATE wallets SET notify=? WHERE id=?', (int(data['notify']), wid))
    return {'ok': True}

@app.delete('/api/wallets/<int:wid>')
def delete_wallet(wid):
    with db() as c:
        c.execute("UPDATE events SET delivery='cancelled' WHERE wallet_id=? AND delivery='pending'", (wid,))
        c.execute('DELETE FROM wallets WHERE id=?', (wid,))
    return {'ok': True}

# Bound manual RPC traffic while the normal worker continues its sweep.
manual_check_lock = threading.Lock()

@app.post('/api/wallets/<int:wid>/check')
def check_wallet(wid):
    with db() as c:
        w = c.execute('SELECT * FROM wallets WHERE id=?', (wid,)).fetchone()
    if not w:
        return jsonify(error='Кошелёк уже удалён. Обновите таблицу.'), 404
    if not manual_check_lock.acquire(blocking=False):
        return jsonify(error='Уже выполняется ручная проверка. Попробуйте через несколько секунд.'), 409
    try:
        cfg = settings()
        errors = {}
        for asset in (['BNB', 'USDT'] if cfg['usdt_enabled'] else ['BNB']):
            balance_col, block_col, checked_col, error_col = ASSET_FIELDS[asset]
            last_error = 'RPC недоступен.'
            for url in cfg['rpc_urls']:
                try:
                    if int(rpc(url, 'eth_chainId', []), 16) != 56:
                        raise RemoteError('RPC подключён не к BSC mainnet (chain ID 56).')
                    if asset == 'USDT':
                        usdt_decimals(rpc, url)
                    block = rpc(url, 'eth_getBlockByNumber', ['finalized', False])
                    height = int(block['number'], 16)
                    if abs(time.time() - int(block['timestamp'], 16)) > 180:
                        raise RemoteError('RPC отстаёт более чем на 3 минуты или часы сервера неверны.')
                    if w[block_col] is not None and height < w[block_col]:
                        raise RemoteError('RPC отстаёт от ранее проверенного блока.')
                    if asset == 'USDT':
                        amount = usdt_balance(rpc, url, w['address'], hex(height))
                    else:
                        raw = rpc(url, 'eth_getBalance', [w['address'], hex(height)])
                        if not isinstance(raw, str) or not raw.startswith('0x'):
                            raise RemoteError('RPC вернул некорректный баланс.')
                        amount = int(raw, 16)
                    record_balance(wid, amount, height, cfg, asset)
                    break
                except (RemoteError, ValueError, KeyError, TypeError) as exc:
                    last_error = str(exc) if isinstance(exc, RemoteError) else 'Некорректный ответ RPC.'
            else:
                errors[asset] = last_error
                with db() as c:
                    c.execute(f'UPDATE wallets SET {error_col}=? WHERE id=?', (last_error, wid))
        if errors:
            raise RemoteError('; '.join(f'{asset}: {err}' for asset, err in errors.items()))
        return {'ok': True}

    finally:
        manual_check_lock.release()

@app.post('/api/settings')
def save_settings():
    data = request.get_json()
    cfg = settings()
    try:
        interval = int(data.get('interval', cfg['interval']))
    except (ValueError, TypeError):
        raise ValueError('Интервал должен быть целым числом.')
    if not 10 <= interval <= 3600:
        raise ValueError('Интервал: от 10 до 3600 секунд.')
    raw_rpc_delay = data.get('rpc_success_delay', cfg['rpc_success_delay'])
    try:
        rpc_success_delay = float(raw_rpc_delay)
    except (TypeError, ValueError, OverflowError):
        raise ValueError('Задержка RPC: выберите 0.2, 0.5 или 1 секунду.') from None
    if not math.isfinite(rpc_success_delay) or rpc_success_delay not in (0.2, 0.5, 1.0):
        raise ValueError('Задержка RPC: выберите 0.2, 0.5 или 1 секунду.')
    threshold = str(data.get('threshold', cfg['threshold']))
    threshold_wei(threshold)
    usdt_threshold = str(data.get('usdt_threshold', cfg['usdt_threshold']))
    threshold_wei(usdt_threshold)
    usdt_enabled = data.get('usdt_enabled', cfg['usdt_enabled'])
    if type(usdt_enabled) is not bool:
        raise ValueError('Неверное значение мониторинга USDT.')
    urls = data.get('rpc_urls', cfg['rpc_urls'])
    if not isinstance(urls, list) or not 1 <= len(urls) <= 5:
        raise ValueError('Нужно от 1 до 5 RPC-адресов.')
    for url in urls:
        if not isinstance(url, str) or len(url) > 2048:
            raise ValueError('Некорректный RPC URL.')
        parsed = urlparse(url)
        if parsed.scheme != 'https' or not parsed.hostname or parsed.username or parsed.fragment:
            raise ValueError('RPC должен начинаться с https://, без логина и фрагмента.')
    enabled = data.get('telegram_enabled', cfg['telegram_enabled'])
    if type(enabled) is not bool:
        raise ValueError('Неверное значение Telegram.')
    token = str(data.get('telegram_token', '')).strip() or cfg['telegram_token']
    if data.get('clear_token'):
        token = ''
    chat = str(data.get('telegram_chat', cfg['telegram_chat'])).strip()
    if token and not re.fullmatch(r'\d+:[A-Za-z0-9_-]{20,}', token):
        raise ValueError('Неверный формат токена Telegram.')
    if chat and not re.fullmatch(r'-?\d{1,20}', chat):
        raise ValueError('Chat ID должен быть числом, для группы может начинаться с минуса.')
    if enabled and (not token or not chat):
        raise ValueError('Для Telegram нужны токен и Chat ID.')
    sheets_enabled = data.get('sheets_enabled', cfg['sheets_enabled'])
    if type(sheets_enabled) is not bool:
        raise ValueError('Неверное значение синхронизации Google.')
    sheets_id = str(data.get('sheets_id', cfg['sheets_id'])).strip()
    if sheets_id.startswith('https://docs.google.com/spreadsheets/d/'):
        sheets_id = sheets_id.split('/d/', 1)[1].split('/', 1)[0].split('?', 1)[0].split('#', 1)[0]
    if sheets_id and not re.fullmatch(r'[A-Za-z0-9_-]{20,200}', sheets_id):
        raise ValueError('Введите ID или ссылку на Google Таблицу.')
    sheets_tab = str(data.get('sheets_tab', cfg['sheets_tab'])).strip()
    if not 1 <= len(sheets_tab) <= 100 or any(ord(ch) < 32 for ch in sheets_tab):
        raise ValueError('Введите название вкладки (1–100 символов).')
    try:
        sheets_interval = int(data.get('sheets_interval', cfg['sheets_interval']))
    except (ValueError, TypeError):
        raise ValueError('Интервал Google должен быть целым числом.')
    if not 60 <= sheets_interval <= 86400:
        raise ValueError('Интервал Google: от 60 до 86400 секунд.')
    if sheets_enabled and (not sheets_id or not (DATA / 'google-service-account.json').is_file()):
        raise ValueError('Укажите таблицу и сначала установите ключ через configure_google.py на VM.')
    withdraw_settings = withdrawals.destination_settings(data,cfg)
    if withdraw_settings['withdraw_destination'] != cfg.get('withdraw_destination', ''):
        if data.get('confirm_destination') != withdraw_settings['withdraw_destination']:
            raise ValueError('Подтвердите новый полный адрес депозита Binance.')
    email_cfg = validate_settings(data, cfg)
    cfg.update(usdt_enabled=usdt_enabled, usdt_threshold=usdt_threshold, interval=interval, rpc_success_delay=rpc_success_delay, threshold=threshold, rpc_urls=urls, telegram_enabled=enabled,
               telegram_token=token, telegram_chat=chat, sheets_enabled=sheets_enabled,
               sheets_id=sheets_id, sheets_tab=sheets_tab, sheets_interval=sheets_interval)
    digest = data.get('telegram_digest', cfg.get('telegram_digest', False))
    if type(digest) is not bool:
        raise ValueError('Неверный режим сводки Telegram.')
    cfg['telegram_digest'] = digest
    cfg.update(email_cfg)
    cfg.update(withdraw_settings)
    with db() as c:
        for k, v in cfg.items():
            c.execute('UPDATE settings SET value=? WHERE key=?', (json.dumps(v), k))
        if not enabled:
            c.execute("UPDATE events SET delivery='cancelled' WHERE delivery='pending'")
        c.execute("""UPDATE email_outbox SET delivery='cancelled' WHERE delivery='pending'
                     AND (?=0 OR recipient!=? OR sender!=?)""",
                  (int(cfg['email_enabled']), cfg['email_to'], cfg['email_from']))
    return {'ok': True}

@app.post('/api/email/test')
def test_email():
    try:
        send_email(settings(), 'BNB Monitor: тестовое письмо. Соединение работает.')
    except EmailError as exc:
        raise RemoteError(str(exc)) from None
    return {'ok': True}

@app.post('/api/sheets/sync')
def request_sync():
    if not settings()['sheets_enabled']:
        raise ValueError('Сначала включите Google Таблицы и сохраните настройки.')
    set_status(sheets_requested=True)
    return {'ok': True}

@app.post('/api/telegram/test')
def test_telegram():
    telegram(settings(), '✅ BNB Monitor: тестовое уведомление. Соединение работает.')
    return {'ok': True}

@app.post('/api/check')
def request_check():
    set_status(check_requested=True)
    return {'ok': True}




import archive_gate
archive_gate.register(app, DATA)
operations.install(app)
swaps.install(app)
withdrawals.install(app)
binance.install(app)
exchanges.install(app)
exchange_usdt.install(app)
wallet_generator.install(app)
import maintenance
maintenance.install(app)

