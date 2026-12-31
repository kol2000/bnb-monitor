"""Offline regression checks. Run with unittest discovery in an isolated container."""
import time
import sqlite3
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch
import test_monitor as base
import archive_budget as budget
import archive_preview as preview
import worker

app = base.mod


class MonitoringUpdate(unittest.TestCase):
    def setUp(self):
        self.fixture = base.MonitorTests()
        self.fixture.setUp()

    def test_timeout_is_read_only_and_resets(self):
        with patch.object(app, 'post_json', side_effect=lambda *a: {'result':app._read_timeout.get()}):
            self.assertEqual(app.monitor_rpc('test','eth_call',[]),5)
            with self.assertRaises(ValueError):
                app.monitor_rpc('test','eth_sendRawTransaction',[])
            self.assertEqual(app.rpc('test','eth_getBalance',[]),30)

    def test_two_reads_keep_order(self):
        gate = threading.Barrier(2,timeout=3)
        def sample(cache,w,asset,col):
            gate.wait()
            return 25,w['id']
        items = [((i,'BNB'),{'id':i}) for i in range(10)]
        with patch.object(worker,'finalized_asset_sample',side_effect=sample), ThreadPoolExecutor(max_workers=2) as pool:
            result = [task.result()[1] for _,_,task in worker.parallel_samples(pool,items,'test',None,0)]
        self.assertEqual(result,list(range(10)))

    def test_budget_rolls_without_new_requests(self):
        c = sqlite3.connect(':memory:')
        self.addCleanup(c.close)
        now = 5000000
        c.execute('CREATE TABLE archive_cu_state(id INTEGER,started REAL)')
        c.execute('INSERT INTO archive_cu_state VALUES(1,1)')
        c.execute('CREATE TABLE archive_cu_usage(stamp REAL,cost INTEGER)')
        c.executemany('INSERT INTO archive_cu_usage VALUES(?,150)',[(now-86000,)]*1200)
        snap = budget.snapshot(c,now)
        self.assertTrue(snap['paused'])
        self.assertEqual(snap['day']['left'],0)
        self.assertEqual(snap['resume'],now+401)
        self.assertFalse(budget.snapshot(c,now+401)['paused'])
        self.assertEqual(c.execute('SELECT count(*) FROM archive_cu_usage').fetchone()[0],1200)

    def test_observation_bound_to_address_and_age(self):
        wid = self.fixture.wallet()
        now = time.time()
        row = dict(wallet_id=wid,address=base.A)
        with app.db() as c:
            c.execute('CREATE TABLE IF NOT EXISTS archive_observed(wallet_id INTEGER PRIMARY KEY,address TEXT,since REAL)')
            c.execute('INSERT OR REPLACE INTO archive_observed VALUES(?,?,?)',(wid,base.A,now))
        self.assertFalse(preview.observed_for_90_days(row,now+89*86400))
        self.assertTrue(preview.observed_for_90_days(row,now+90*86400))
        self.assertFalse(preview.observed_for_90_days(dict(row,address=base.B),now+91*86400))

    def test_observation_only_requires_empty_wallet(self):
        row = dict(wallet_id=self.fixture.wallet(),address=base.A,decision='candidate',
                   scan_method='count',cutoff_block=10,tip_block=20)
        state = {'eth_chainId':'0x38','eth_blockNumber':'0x15','eth_getTransactionCount':'0x0',
                 'eth_getBalance':'0x1','eth_call':'0x'+'0'*64,'nr_getAssetTransfersCount':'0x0'}
        with patch.object(preview,'rpc',side_effect=lambda method,params:state[method]), \
             patch.object(preview,'RPC_GUARD',lambda method:None), \
             patch.object(preview,'block_data',return_value=time.time()-91*86400), \
             patch.object(preview,'verification_block',return_value=(int(time.time()),'hash')), \
             patch.object(preview,'observed_for_90_days',return_value=True):
            self.assertEqual(preview.verify_candidate(row,sleeper=lambda _:None)[0],'age_unknown')
            state['eth_getBalance']='0x0'
            self.assertEqual(preview.verify_candidate(row,sleeper=lambda _:None)[0],'verified_snapshot')
            state['nr_getAssetTransfersCount']='0x1'
            self.assertEqual(preview.verify_candidate(row,sleeper=lambda _:None)[0],'active')
