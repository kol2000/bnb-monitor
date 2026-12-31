"""Conservative local CU budget for automatic archive RPC only."""
import time
from pathlib import Path
import sqlite3


def db():
    from app import db as connect
    return connect()


def paused_before_import(root):
    """Do not initialize Flask or request a write lock while the budget is paused."""
    root = Path(root).resolve()
    path = root / 'monitor.db'
    if (root / 'archive-auto-move.json').exists() or not path.is_file():
        return False
    conn = sqlite3.connect(path.as_uri()+'?mode=ro', uri=True, timeout=2)
    try:
        info = snapshot(conn)
        return bool(info and info['paused'])
    finally:
        conn.close()


class BudgetPause(Exception):
    pass


def limits(started, now):
    return (55000, 1800000) if now-started < 31*86400 else (180000, 6000000)


def snapshot(c, now=None):
    """Estimate availability of the next 15,000 CU batch in both windows."""
    now = time.time() if now is None else now
    tables = {r[0] for r in c.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if not {'archive_cu_state','archive_cu_usage'} <= tables:
        return None
    state = c.execute('SELECT started FROM archive_cu_state WHERE id=1').fetchone()
    if not state:
        return None
    started = state[0]
    result = {'resume': max(now, started)}
    for key, days, cap in zip(('day','month'), (1,31), limits(started,now)):
        span = days*86400
        rows = c.execute('SELECT stamp,cost FROM archive_cu_usage WHERE stamp>=? ORDER BY stamp',
                         (now-span,)).fetchall()
        used = sum(r[1] for r in rows)
        result[key] = {'used':used, 'limit':cap, 'left':max(0,cap-used)}
        need = used + 15000 - cap
        if need > 0:
            for stamp, cost in rows:
                need -= cost
                if need <= 0:
                    resume = stamp+span+1
                    if now < started+31*86400:
                        resume = min(resume, started+31*86400)
                    result['resume'] = max(result['resume'], resume)
                    break
    result['paused'] = result['resume'] > now
    return result


def reserve(method, now=None):
    now = time.time() if now is None else now
    # Charge every attempt, including failures; ordinary RPC is overestimated.
    cost = 250 if method == 'nr_getAssetTransfers' else 150
    with db() as c:
        c.execute('BEGIN IMMEDIATE')
        c.execute('CREATE TABLE IF NOT EXISTS archive_cu_usage (stamp REAL, cost INTEGER)')
        c.execute('CREATE TABLE IF NOT EXISTS archive_cu_state (id INTEGER PRIMARY KEY, started REAL, next_request REAL)')
        c.execute('INSERT OR IGNORE INTO archive_cu_state VALUES(1,?,0)', (now,))
        state = c.execute('SELECT * FROM archive_cu_state WHERE id=1').fetchone()
        if now < state['started']:
            raise BudgetPause('Часы сервера переведены назад; расход CU приостановлен.')
        daily_limit, window_limit = limits(state['started'],now)
        c.execute('DELETE FROM archive_cu_usage WHERE stamp<?', (now-31*86400,))
        rolling, daily = c.execute('SELECT COALESCE(SUM(cost),0), COALESCE(SUM(CASE WHEN stamp>? THEN cost ELSE 0 END),0) FROM archive_cu_usage', (now-86400,)).fetchone()
        if rolling+cost > window_limit or daily+cost > daily_limit:
            raise BudgetPause('Пауза автоархива: достигнут бюджет CU; продолжение автоматически после освобождения бюджета.')
        if state['next_request'] > now:
            return state['next_request']-now
        c.execute('INSERT INTO archive_cu_usage VALUES(?,?)', (now,cost))
        c.execute('UPDATE archive_cu_state SET next_request=? WHERE id=1', (now+cost/150+0.15,))
    return 0


def guard(method):
    while True:
        delay = reserve(method)
        if not delay:
            return
        time.sleep(min(delay, 2))
