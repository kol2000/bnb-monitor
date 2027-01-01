"""Only disposable files, local SQLite and mocks; no Docker daemon or network."""
import contextlib
import io
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import unittest
from unittest.mock import patch, MagicMock

import test_monitor as base
import archive_gate as gate
import archive_runner as host
import archive_auto as auto
import manage


class OnlineArchive(unittest.TestCase):
    def setUp(self):
        tmp=tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root=Path(tmp.name)
        for obj,key,value in [(host,'STATE',self.root),(auto,'DATA',self.root),
                              (auto,'PLAN',self.root/'archive-auto-plan.json'),
                              (auto,'JOURNAL',self.root/'archive-auto-move.json')]:
            p=patch.object(obj,key,value)
            p.start()
            self.addCleanup(p.stop)
        p=patch.object(host,'notify')
        self.notice=p.start()
        self.addCleanup(p.stop)

    def test_git_failure_permanently_pauses_before_any_container(self):
        with patch.object(host,'preflight',side_effect=RuntimeError), patch.object(host.subprocess,'run') as cmd:
            self.assertEqual(host.cycle({}),1)
            state=json.loads((self.root/'state.json').read_text())
            self.assertTrue(state['paused'])
            self.assertEqual(host.cycle(state),0)
            cmd.assert_not_called()
            self.notice.assert_called_once()

    def test_git_systemd_runs_as_owner(self):
        with patch.dict(os.environ,{},clear=True),patch.object(manage.os,'geteuid',return_value=0), \
             patch.object(manage.subprocess,'run') as r:
            manage.run(['git','rev-parse','HEAD'])
            self.assertEqual(r.call_args.kwargs['user'],manage.ROOT.stat().st_uid)

    def test_no_candidates_or_busy_does_not_backup_or_stop(self):
        with patch.object(host,'preflight'),patch.object(host.subprocess,'run') as cmd, \
             patch.object(host.manage,'backup') as backup:
            cmd.return_value.returncode=0
            self.assertEqual(host.cycle({}),0)
            self.assertFalse(any('stop' in call.args[0] for call in cmd.call_args_list))
            backup.assert_not_called()

    def test_backoff_persists_and_can_resume_without_running(self):
        for i in range(3):
            f=self.root/'state.json'
            state=json.loads(f.read_text()) if f.exists() else {}
            host.failed(state,'prepare')
            self.assertEqual(state['failures'],i+1)
            self.assertGreater(state['retry'],state['at'])
            with patch.object(host,'preflight') as check:
                self.assertEqual(host.cycle(state),0)
                check.assert_not_called()
        self.assertTrue(state['paused'])
        self.notice.assert_called_once()
        with patch.object(sys,'argv',['runner','resume']),patch.object(host,'preflight'),patch.object(host.os,'chdir'),patch.object(host.os,'umask'):
            self.assertEqual(host.main(),0)
        self.assertEqual(json.loads(f.read_text())['failures'],0)

    def test_all_live_states_including_retired_venue(self):
        c=sqlite3.connect(':memory:')
        self.addCleanup(c.close)
        for table,state in [('withdrawals','pending2'),('swaps','running'),('usdt_withdrawals','sending'),
                            ('binance_jobs','buying'),('mexc_jobs','bought'),('exchange_jobs','ordering'),
                            ('generated_batches','uncertain')]:
            c.execute('CREATE TABLE '+table+'(state TEXT, attempted1 INTEGER)')
            c.execute('INSERT INTO '+table+' VALUES(?,0)',(state,))
            with self.assertRaises(gate.Busy): gate.assert_idle(c)
            c.execute("UPDATE "+table+" SET state='done'")
            gate.assert_idle(c)
        c.execute("INSERT INTO withdrawals VALUES('preview',1)")
        with self.assertRaises(gate.Busy): gate.assert_idle(c)

    def test_contention_and_monitor_writes(self):
        with gate.gate(self.root):
            with self.assertRaises(gate.Busy),gate.gate(self.root,True): pass
        result=[]
        def attempt():
            try:
                with gate.gate(self.root): result.append('entered')
            except gate.Busy: result.append('busy')
        with gate.gate(self.root,True):
            t=threading.Thread(target=attempt)
            t.start();t.join(3)
            self.assertEqual(result,['busy'])
            with self.assertRaises(gate.Busy),gate.gate(self.root,True): pass
            self.assertFalse(gate.sheet_job(self.root,lambda:self.fail('unexpected write')))
            base.mod.set_status(worker_seen=time.time())
            with base.mod.db() as c:
                self.assertIsNotNone(c.execute("SELECT value FROM status WHERE key='worker_seen'").fetchone())
        with gate.gate(self.root): pass

    def test_crash_releases_lock_but_journal_fences_writes(self):
        code="import os,archive_gate as g,sys;from pathlib import Path\nwith g.gate(Path(sys.argv[1]),True): os._exit(9)"
        self.assertEqual(subprocess.run([sys.executable,'-c',code,str(self.root)]).returncode,9)
        with gate.gate(self.root): pass
        auto.JOURNAL.write_text('{}')
        with self.assertRaises(gate.Busy),gate.gate(self.root): pass
        with gate.gate(self.root,True): pass

    def test_backup_failure_never_commits(self):
        for stage in ('backup','verify'):
            proc=MagicMock()
            proc.__enter__.return_value=proc
            proc.stdout=io.StringIO('ARCHIVE_READY_V2\n')
            with patch.object(host.subprocess,'Popen',return_value=proc), \
                 patch.object(manage,'backup',side_effect=RuntimeError if stage=='backup' else None), \
                 patch.object(manage,'verify_backup',side_effect=RuntimeError):
                self.assertEqual(host.guarded({}),1)
                proc.stdin.write.assert_not_called()
                proc.stdin.close.assert_called()

    def test_handshake_and_apply_failure(self):
        auto.PLAN.write_text('{}')
        with patch.object(gate,'assert_idle'),patch.object(auto,'apply',side_effect=RuntimeError) as move:
            with patch.object(sys,'stdin',io.StringIO('')):
                with self.assertRaises(auto.RemoteError):auto.guarded_apply()
                move.assert_not_called()
            with patch.object(sys,'stdin',io.StringIO('VERIFIED\n')):
                with self.assertRaises(RuntimeError):auto.guarded_apply()
                move.assert_called_once()
        with gate.gate(self.root): pass

    def test_wal_snapshot_is_consistent_and_excludes_uncommitted_rows(self):
        src=self.root/'source';src.mkdir()
        dst=self.root/'backup';dst.mkdir()
        c=sqlite3.connect(src/'monitor.db')
        self.addCleanup(c.close)
        c.execute('PRAGMA journal_mode=WAL')
        c.execute('CREATE TABLE sample(n INTEGER)')
        c.execute('INSERT INTO sample VALUES(42)');c.commit()
        c.execute('INSERT INTO sample VALUES(43)')
        script=manage.ONLINE_SNAPSHOT.replace('/source',str(src)).replace('/backup/',str(dst)+'/')
        subprocess.run([sys.executable,'-c',script],check=True,timeout=10)
        c.rollback()
        with tarfile.open(dst/'data.tar.gz') as t:
            self.assertEqual(t.getnames(),['data/monitor.db'])
            copy=dst/'copy.db'
            copy.write_bytes(t.extractfile('data/monitor.db').read())
        with contextlib.closing(sqlite3.connect(copy)) as restored:
            self.assertEqual(restored.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(restored.execute('SELECT * FROM sample').fetchall(),[(42,)])

    def test_authenticated_api_lock_and_read_only_status(self):
        fixture=base.MonitorTests()
        fixture.setUp()
        with gate.gate(base.mod.DATA,True):
            self.assertEqual(fixture.client.get('/healthz').status_code,200)
            for url in ('withdrawals/job/confirm','swaps/job/confirm',
                        'binance/job/buy','exchanges/gate/job/withdraw',
                        'exchanges/bybit/job/confirm','usdt-withdrawals/binance/job/confirm'):
                self.assertEqual(fixture.post(url,{}).status_code,409,url)

    def test_two_host_runners(self):
        import fcntl
        with (self.root/'runner.lock').open('a') as lock:
            fcntl.flock(lock,fcntl.LOCK_EX)
            with patch.object(host,'cycle') as cycle,patch.object(host.os,'chdir'),patch.object(host.os,'umask'),patch.object(sys,'argv',['runner','run']):
                self.assertEqual(host.main(),0)
                cycle.assert_not_called()

    def test_vm_restart_after_uncommitted_archive_write(self):
        path=self.root/'crash.db'
        with contextlib.closing(sqlite3.connect(path)) as c:
            c.execute('PRAGMA journal_mode=WAL')
            c.execute('CREATE TABLE wallets(id INTEGER PRIMARY KEY)')
            c.execute('INSERT INTO wallets VALUES(1)')
            c.commit()
        code="""import os,sqlite3,sys
c=sqlite3.connect(sys.argv[1])
c.execute('BEGIN IMMEDIATE')
c.execute('DELETE FROM wallets')
os._exit(10)
"""
        self.assertEqual(subprocess.run([sys.executable,'-c',code,str(path)]).returncode,10)
        with contextlib.closing(sqlite3.connect(path)) as c:
            self.assertEqual(c.execute('PRAGMA integrity_check').fetchone()[0],'ok')
            self.assertEqual(c.execute('SELECT * FROM wallets').fetchall(),[(1,)])
