import unittest
import tempfile
import time
import json
import threading
from pathlib import Path
from test_core import claude
from test_storage import BOOK
from ledger.core import PriceBook
from ledger.storage import Store
try:
    from ledger.monitor import Monitor
except ImportError:
    Monitor=None


class MonitorTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(Monitor,'Live file monitor has not been implemented')
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name)
        self.logs=self.root/'logs';self.logs.mkdir()
        self.book=PriceBook(BOOK);self.db=self.root/'db.sqlite'
        self.messages=[]
        self.m=Monitor(self.db,self.book,[('claude',str(self.logs))],self.messages.append,debounce=.1,reconcile=300)

    def tearDown(self):
        if hasattr(self,'m'):self.m.stop();self.tmp.cleanup()

    def wait_for(self,predicate,seconds=6):
        deadline=time.monotonic()+seconds
        while time.monotonic()<deadline:
            if predicate():return
            time.sleep(.05)
        self.fail('Monitor did not deliver expected update')

    def test_new_file_then_append_updates_without_full_rescan(self):
        self.m.start();self.wait_for(lambda:any(x.get('kind')=='ready' for x in self.messages))
        f=self.logs/'session.jsonl';f.write_text(json.dumps(claude())+'\n',encoding='utf-8')
        self.wait_for(lambda:self.m.metrics['events']>=1)
        with f.open('a',encoding='utf-8') as out:out.write(json.dumps(claude(mid='m2'))+'\n')
        self.wait_for(lambda:self.m.metrics['events']>=2)
        self.assertEqual(self.m.metrics['scans'],1)
        s=Store(self.db,self.book);self.assertEqual(s.report(0,4102444800)['total']['tokens'],700);s.close()

    def test_stop_joins_worker_and_watcher(self):
        self.m.start();self.wait_for(lambda:any(x.get('kind')=='ready' for x in self.messages))
        self.m.stop();self.assertFalse(self.m.worker.is_alive())

    def test_existing_files_import_and_request_scan_skips_unchanged(self):
        (self.logs/'s.jsonl').write_text(json.dumps(claude())+'\n',encoding='utf-8')
        self.m.start();self.wait_for(lambda:any(x.get('kind')=='ready' for x in self.messages))
        before=self.m.metrics['bytes'];self.m.request_scan()
        self.wait_for(lambda:self.m.metrics['scans']==2)
        self.assertEqual(self.m.metrics['bytes'],before)

    def test_corrupt_archive_does_not_stop_tracking(self):
        (self.logs/'bad.jsonl.zst').write_bytes(b'not a zstd stream')
        (self.logs/'good.jsonl').write_text(json.dumps(claude())+'\n')
        self.m.start();self.wait_for(lambda:any(x.get('kind')=='ready' for x in self.messages))
        self.assertTrue(self.m.worker.is_alive())
        self.assertGreater(self.m.metrics['errors'],0)
        self.assertEqual(self.m.metrics['events'],1)

if __name__=='__main__':unittest.main()
