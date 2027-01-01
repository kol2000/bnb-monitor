"""Scheduled archive batches; no fund transfers. Run through the host runner."""
import fcntl
import json
import os
import sys
import time
import uuid
from contextlib import contextmanager
if __name__ == '__main__' and sys.argv[1:] == ['prepare']:
    from archive_budget import paused_before_import
    if paused_before_import(os.environ.get('DATA_DIR','/data')):
        print('Пауза автоархива: на новую партию пока не хватает CU.', flush=True)
        raise SystemExit(12)

import archive_approved as move
import archive_preview as preview
from archive_budget import guard, BudgetPause, snapshot
from app import DATA, db, settings, RemoteError

PLAN = DATA / 'archive-auto-plan.json'
JOURNAL = DATA / 'archive-auto-move.json'
RECHECK = 7 * 86400


def atomic(path, data):
    tmp = path.with_suffix('.tmp')
    with tmp.open('w') as f:
        json.dump(data, f); f.flush(); os.fsync(f.fileno())
    os.replace(tmp, path)
    fd = os.open(path.parent, os.O_RDONLY)
    try: os.fsync(fd)
    finally: os.close(fd)


@contextmanager
def lock():
    with (DATA / 'archive-verification.lock').open('a') as f:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        yield


def eligible(status, evidence):
    try:
        return (status in ('verified_snapshot', 'has_balance') and
                0 <= int(evidence.get('bnb_wei', '-1')) <= move.MAX_BNB and
                0 <= int(evidence.get('usdt_units', '-1')) <= move.MAX_USDT)
    except (ValueError, TypeError):
        return False


class ConfigurationError(RemoteError):
    pass


def prepare():
    cfg = settings()
    if not cfg['sheets_enabled'] or cfg['sheets_tab'] != move.SOURCE:
        raise ConfigurationError('Автоархив: требуется синхронизация листа bnb кошельки.')
    with lock():
        # A lost response is reconciled before any new scan or move.
        if JOURNAL.exists():
            return 10
        now = time.time()
        with db() as c:
            budget = snapshot(c, now)
        # Accumulate enough for a useful batch instead of spending each released
        # request on repeated startup checks. Reconciliation always has priority.
        if budget and budget['paused']:
            raise BudgetPause('Пауза автоархива: ожидаем освобождения CU.')
        if PLAN.exists():
            return 10
        with db() as c:
            preview.schema(c)
            c.execute('CREATE TABLE IF NOT EXISTS archive_observed (wallet_id INTEGER PRIMARY KEY, address TEXT, since REAL)')
            c.execute('''INSERT INTO archive_observed(wallet_id,address,since)
                         SELECT id,address,? FROM wallets WHERE 1
                         ON CONFLICT(wallet_id) DO UPDATE SET address=excluded.address,since=excluded.since
                         WHERE archive_observed.address!=excluded.address''', (now,))
            c.execute('CREATE TABLE IF NOT EXISTS archive_auto_attempts (wallet_id INTEGER PRIMARY KEY, address TEXT, checked REAL, result TEXT)')
            candidates = [dict(r) for r in c.execute('''SELECT p.* FROM archive_activity_preview p
                JOIN wallets w ON w.id=p.wallet_id AND w.address=p.address
                LEFT JOIN archive_auto_attempts a ON a.wallet_id=w.id AND a.address=w.address
                WHERE p.decision='candidate' AND COALESCE(a.checked,0)<?
                ORDER BY COALESCE(a.checked,0),w.id LIMIT 5''', (now-RECHECK,))]
        selected = {}
        boundary = None
        for row in candidates:
            if selected:
                # Persist a verified selection before another check can exhaust CU.
                with db() as c:
                    remaining = snapshot(c)
                if remaining and min(remaining['day']['left'],remaining['month']['left']) < 15000:
                    break
            # Slide only inside a fully checked interval. Never extend its tip here.
            if row.get('scan_method') == 'count' and (row.get('checked_at') or now) <= now-RECHECK:
                if boundary is None:
                    tip, _ = preview.safe_tip()
                    boundary = preview.find_cutoff(tip, now)
                cutoff = min(boundary, row['tip_block']-1)
                if cutoff > row['cutoff_block']:
                    with db() as c:
                        changed = c.execute("""UPDATE archive_activity_preview SET cutoff_block=?
                            WHERE wallet_id=? AND address=? AND decision='candidate' AND tip_block=?
                            AND cutoff_block=? AND scan_method='count'""",
                            (cutoff,row['wallet_id'],row['address'],row['tip_block'],row['cutoff_block']))
                        if not changed.rowcount:
                            continue
                    row['cutoff_block'] = cutoff
            status, detail, evidence = preview.verify_candidate(row)
            with db() as c:
                c.execute('INSERT OR REPLACE INTO archive_auto_attempts VALUES(?,?,?,?)',
                          (row['wallet_id'], row['address'], time.time(), status))
                if status == 'active':
                    c.execute("""UPDATE archive_activity_preview SET decision='active',detail=?,checked_at=?
                                 WHERE wallet_id=? AND address=? AND decision='candidate'""",
                              ('При сверке найдена активность',time.time(),row['wallet_id'],row['address']))
            advance_checkpoint(row, status, evidence)
            if eligible(status, evidence):
                selected[str(row['wallet_id'])] = row['address'].lower()
        if selected:
            atomic(PLAN, {'spreadsheet': cfg['sheets_id'], 'selected': selected})
            print('Автоархив: подготовлено', len(selected), flush=True)
            return 10
        # Completed previews are refreshed weekly, partial scans resume first.
        with db() as c:
            row = c.execute('''SELECT w.id FROM wallets w
                LEFT JOIN archive_activity_preview p ON p.wallet_id=w.id
                WHERE p.wallet_id IS NULL OR p.address!=w.address OR p.decision='scanning'
                   OR p.scan_method!='count' OR (p.decision!='candidate' AND p.checked_at<?)
                ORDER BY CASE WHEN p.decision='scanning' THEN 0 ELSE 1 END,
                    COALESCE(p.checked_at,0),w.id LIMIT 1''', (now-RECHECK,)).fetchone()
        if row:
            result = preview.scan(wallet_id=row['id'], requests=100)
            # Do not emit upstream error text or credential-containing payloads.
            print('Автоархив: проверка', row['id'], 'шагов', result['rpc_transfer_requests'],
                  'ошибок', result['failed'], flush=True)
        else:
            print('Автоархив: очередь актуальна.', flush=True)
        return 0


def advance_checkpoint(row, status, evidence):
    # Only these verifier results prove a completely empty tail in both directions.
    # Retain a 50k-block overlap; revalidate the evidence block before persisting.
    if status not in ('age_unknown', 'verified_snapshot', 'has_balance'):
        return
    if not all(k in evidence for k in ('head', 'head_timestamp', 'head_hash')):
        return
    head = evidence['head']
    if preview.verification_block(head) != (evidence['head_timestamp'], evidence['head_hash']):
        return
    tip = max(row['tip_block'], head-preview.INDEXER_LAG_BLOCKS)
    with db() as c:
        c.execute("""UPDATE archive_activity_preview SET tip_block=?, checked_at=?
            WHERE wallet_id=? AND address=? AND tip_block=? AND decision='candidate'
            AND EXISTS(SELECT 1 FROM wallets w WHERE w.id=wallet_id AND w.address=archive_activity_preview.address)""",
            (tip,time.time(),row['wallet_id'],row['address'],row['tip_block']))


def apply():
    # The calling guard owns the exclusive finance and Sheets lock.
    move.JOURNAL = JOURNAL
    if JOURNAL.exists():
        move.APPROVED = {}
    else:
        plan = json.loads(PLAN.read_text())
        if plan['spreadsheet'] != settings()['sheets_id']:
            raise RemoteError('Изменилась Google Таблица.')
        move.APPROVED = {int(k): v for k, v in plan['selected'].items()}
    move.main(allow_empty=True)
    if JOURNAL.exists():
        j = json.loads(JOURNAL.read_text())
        if j.get('state') != 'done' or j.get('cleanup') != 'done':
            raise RemoteError('Перенос требует сверки; следующая партия заблокирована.')
        # Preserve durable audit records, but allow the next independent batch.
        # Delete plan first: a crash leaves the completed journal to reconcile.
        PLAN.unlink(missing_ok=True)
        os.replace(JOURNAL, DATA / ('archive-auto-done-' + j['job'] + '.json'))
    else:
        PLAN.unlink(missing_ok=True)  # Every candidate failed the fresh pre-move check.
    print('Автоархив: партия завершена.', flush=True)


def guarded_apply():
    from archive_gate import gate, assert_idle, Busy
    try:
        with gate(DATA, exclusive=True):
            with db() as c:
                assert_idle(c)
            if not (PLAN.exists() or JOURNAL.exists()):
                return
            # The host must verify its encrypted snapshot before allowing a move.
            print('ARCHIVE_READY_V2', flush=True)
            if sys.stdin.readline().strip() != 'VERIFIED':
                raise RemoteError('Нет подтверждения резервной копии. Перенос отменён.')
            with db() as c:
                assert_idle(c)
            apply()
    except Busy:
        raise SystemExit(11)


if __name__ == '__main__':
    os.umask(0o077)
    preview.RPC_GUARD = guard
    try:
        if sys.argv[1:] == ['prepare']:
            raise SystemExit(prepare())
        if sys.argv[1:] == ['guarded']:
            guarded_apply()
        else:
            raise ValueError('Use prepare or guarded')
    except ConfigurationError as exc:
        print(str(exc), flush=True)
        raise SystemExit(13)
    except BudgetPause as exc:
        print(str(exc), flush=True)
        raise SystemExit(12)
    except Exception as exc:
        print('Автоархив остановлен:', str(exc) if isinstance(exc, RemoteError) else type(exc).__name__, flush=True)
        raise SystemExit(1)
