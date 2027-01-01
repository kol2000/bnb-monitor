"""One Linux volume shared by web, worker and archive. No network I/O in SQLite transactions."""
from contextlib import contextmanager
import fcntl
import os


class Busy(Exception):
    pass


@contextmanager
def gate(root, exclusive=False):
    path = root / 'archive-finance.lock'
    with os.fdopen(os.open(path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600), 'r+b') as handle:
        try:
            fcntl.flock(handle, (fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH) | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Busy('Архив и финансовые операции не могут выполняться одновременно.') from None
        if not exclusive and (root / 'archive-auto-move.json').exists():
            raise Busy('Нужна сверка незавершённой архивации. Новые операции временно заблокированы.')
        yield


def register(app, root):
    from flask import request, g

    @app.before_request
    def reserve():
        if request.method in ('GET','HEAD','OPTIONS') or request.path in ('/api/login','/api/logout','/api/check'):
            return
        lock = gate(root)
        try:
            lock.__enter__()
        except Busy as exc:
            return {'error':str(exc)}, 409
        g.archive_guard = lock

    @app.teardown_request
    def release(exc):
        lock = g.pop('archive_guard', None)
        if lock is not None:
            lock.__exit__(None,None,None)


def sheet_job(root, fn, *args):
    try:
        with gate(root):
            fn(*args)
        return True
    except Busy:
        return False


def assert_idle(c):
    # Unknown states fail closed, including migrations from a retired venue.
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table in ('withdrawals','swaps','binance_jobs','mexc_jobs','exchange_jobs',
                  'usdt_withdrawals','generated_batches'):
        if table not in tables:
            continue
        danger = "state IS NULL OR state NOT IN ('done','closed','failed','cancelled','expired','preview')"
        columns = {r[1] for r in c.execute('PRAGMA table_info('+table+')')}
        flags = [k for k in ('hash','raw','hash1','hash2','raw1','raw2','attempted','attempted1','attempted2')
                 if k in columns]
        if 'hashes' in columns:
            danger += " OR (state='preview' AND COALESCE(hashes,'[]')!='[]')"
        if flags:
            checks = [('COALESCE('+k+',0)!=0' if k.startswith('attempted') else k+' IS NOT NULL') for k in flags]
            danger += " OR (state='preview' AND ("+' OR '.join(checks)+'))'
        if c.execute('SELECT 1 FROM '+table+' WHERE '+danger+' LIMIT 1').fetchone():
            raise Busy('Незавершённая операция: '+table)


def live_wallet(c, row, plan):
    wallet = c.execute('SELECT address FROM wallets WHERE id=?',(row['wallet_id'],)).fetchone()
    if not wallet or wallet[0].lower()!=plan['source'].lower():
        raise ValueError('Кошелёк больше не находится в мониторинге. Подтверждение отменено.')


def validate_signed(raw, txhash):
    from eth_utils import keccak
    try:
        if raw and txhash and raw.startswith('0x') and len(raw)>2 and '0x'+keccak(bytes.fromhex(raw[2:])).hex()==txhash:
            return
    except (ValueError,TypeError,AttributeError):
        pass
    raise ValueError('Подписанные данные или хеш отсутствуют либо расходятся. Нужна ручная сверка.')
