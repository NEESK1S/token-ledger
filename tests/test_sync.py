import gzip
import json
import shutil
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from ledger.core import Parser, PriceBook
from ledger.storage import Store
from test_core import claude, codex
from test_storage import BOOK

try:
    from ledger.sync import Exchange, SyncWorker, validate_config
except ImportError:
    Exchange = SyncWorker = validate_config = None


class ExchangeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(Exchange, 'Usage exchange is not implemented')
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Store(self.root/'a.sqlite', PriceBook(BOOK))
        self.b = Store(self.root/'b.sqlite', PriceBook(BOOK))
        self.x = Exchange(self.a, self.root/'a', 'Laptop')
        self.y = Exchange(self.b, self.root/'b', 'Lab PC')

    def tearDown(self):
        if hasattr(self, 'a'):
            self.a.close(); self.b.close(); self.tmp.cleanup()

    def add(self, store, mid, output=20):
        record = claude(mid=mid, output=output)
        record['effort'] = 'high'
        record['message']['usage']['speed'] = 'standard'
        with store.db:
            store._put(Parser('claude', 'file').feed(record))

    def total(self, store):
        return store.report(0, 4102444800)['total']['tokens']

    def test_two_devices_merge_without_echo_or_duplicate_counts(self):
        self.add(self.a, 'shared'); self.add(self.a, 'laptop')
        self.add(self.b, 'shared'); self.add(self.b, 'lab')
        pa = self.x.export(); pb = self.y.export()
        self.x.receive(pb); self.y.receive(pa)
        for _ in range(3):
            self.x.receive(self.y.export()); self.y.receive(self.x.export())
        self.assertEqual(self.total(self.a), 1050)
        self.assertEqual(self.total(self.b), 1050)
        rows = [json.loads(x) for x in gzip.decompress(pa.read_bytes()).splitlines()]
        self.assertEqual(sum(x['kind']=='event' for x in rows), 2)

    def test_codex_copied_session_is_counted_once_on_each_device(self):
        for store in (self.a, self.b):
            parser = Parser('codex', 'session')
            parser.feed({'type':'turn_context','payload':{'model':'gpt-6.1-sol','effort':'high','turn_id':'turn1'}})
            with store.db:
                store._put(parser.feed(codex('2026-11-11T12:00:00Z', 100, 40, 20)))
        self.y.receive(self.x.export()); self.x.receive(self.y.export())
        self.assertEqual(self.total(self.a), 120)
        self.assertEqual(self.total(self.b), 120)

    def test_stale_snapshot_cannot_roll_back_newer_usage(self):
        self.add(self.a, 'stream', 2)
        path = self.x.export(); old = self.root/'old.jsonl.gz'; shutil.copy2(path, old)
        self.y.receive(path)
        self.add(self.a, 'stream', 20)
        self.y.receive(self.x.export())
        self.y.receive(old)
        self.assertEqual(self.total(self.b), 350)

    def test_suppression_correction_propagates_and_survives_stale_replay(self):
        self.add(self.a, 'duplicate')
        path = self.x.export(); old = self.root/'old.jsonl.gz'; shutil.copy2(path, old)
        self.y.receive(path)
        key = self.a.db.execute('SELECT key FROM events').fetchone()[0]
        with self.a.db: self.a._suppress(key, 'fork-replay')
        self.y.receive(self.x.export()); self.y.receive(old)
        self.assertEqual(self.total(self.b), 0)

    def test_restart_retains_device_identity_and_import_checkpoints(self):
        self.add(self.a, 'one'); path = self.x.export(); self.y.receive(path)
        old_id = self.y.device
        self.b.close(); self.b = Store(self.root/'b.sqlite', PriceBook(BOOK))
        self.y = Exchange(self.b, self.root/'b', 'Lab PC')
        self.assertEqual(self.y.device, old_id)
        self.assertEqual(self.y.receive(path), 0)
        self.assertEqual(self.total(self.b), 350)

    def test_unchanged_export_keeps_same_file_and_revision(self):
        self.add(self.a, 'one'); path = self.x.export()
        before = path.read_bytes(), path.stat().st_mtime_ns
        self.assertEqual(path, self.x.export())
        self.assertEqual((path.read_bytes(), path.stat().st_mtime_ns), before)

    def test_updates_transfer_only_changes_after_checkpoint(self):
        for n in range(20):self.add(self.a,str(n))
        base=self.x.export();self.y.receive(base)
        self.add(self.a,'new')
        delta=self.x.export()
        rows=[json.loads(x) for x in gzip.decompress(delta.read_bytes()).splitlines()]
        self.assertFalse(rows[0].get('checkpoint',True))
        self.assertEqual(sum(x['kind']=='event' for x in rows),1)
        self.y.receive(delta);self.assertEqual(self.total(self.b),21*350)
        self.assertEqual(len(list((self.root/'a').glob('*.jsonl.gz'))),2)

    def test_delta_waits_for_its_checkpoint_then_recovers(self):
        self.add(self.a,'one');base=self.x.export();self.add(self.a,'two');delta=self.x.export()
        with self.assertRaises(ValueError):self.y.receive(delta)
        self.assertEqual(self.total(self.b),0)
        self.y.receive(base);self.y.receive(delta)
        self.assertEqual(self.total(self.b),700)

    def test_idle_export_does_not_rescan_usage_tables(self):
        self.add(self.a,'one');self.x.export();statements=[]
        self.a.db.set_trace_callback(statements.append)
        self.x.export();self.a.db.set_trace_callback(None)
        self.assertFalse(any('FROM events' in q or 'FROM codex_snapshots' in q for q in statements))

    def test_export_excludes_prompts_paths_credentials_and_local_prices(self):
        record = claude(); record['message']['content'] = [{'text':'PRIVATE PROMPT'}]
        record['cwd'] = 'C:/secret/project'; record['token'] = 'SECRET TOKEN'
        log = self.root/'private-path.jsonl'; log.write_text(json.dumps(record)+'\n')
        self.a.ingest(log, 'claude')
        text = gzip.decompress(self.x.export().read_bytes()).decode()
        for secret in ('PRIVATE PROMPT','secret/project','SECRET TOKEN','private-path','cost_nano','price_version'):
            self.assertNotIn(secret, text)

    def test_import_reprices_using_receiver_price_table(self):
        self.add(self.a, 'one')
        data = json.loads(json.dumps(BOOK)); data['models']['claude-opus-5-5']['output'] = 40
        self.b.book = PriceBook(data)
        self.y.receive(self.x.export())
        self.assertAlmostEqual(self.b.report(0,4102444800)['total']['usd'], .00145)

    def test_complete_remote_stream_fills_partial_local_copy(self):
        self.add(self.a,'stream',2); self.add(self.b,'stream',20)
        self.x.receive(self.y.export())
        self.assertEqual(self.total(self.a),350)

    def test_label_change_is_published_even_without_new_usage(self):
        self.add(self.a,'one');path=self.x.export();before=path.read_bytes()
        self.x=Exchange(self.a,self.root/'a','Renamed laptop')
        self.assertNotEqual(self.x.export().read_bytes(),before)
        self.assertEqual(json.loads(gzip.decompress(self.x.export().read_bytes()).splitlines()[0])['label'],'Renamed laptop')

    def test_truncated_or_malformed_packet_rolls_back_all_rows(self):
        self.add(self.a, 'one'); path = self.x.export()
        rows = gzip.decompress(path.read_bytes()).splitlines()
        for content in (b'\n'.join(rows[:-1]), b'\n'.join(rows[:-1])+b'\n{broken\n'):
            broken = self.root/'broken.jsonl.gz'; broken.write_bytes(gzip.compress(content))
            with self.assertRaises((ValueError, EOFError)):
                self.y.receive(broken)
            self.assertEqual(self.total(self.b), 0)

    def test_negative_counts_or_extra_fields_are_rejected(self):
        self.add(self.a, 'one'); path = self.x.export()
        rows = [json.loads(x) for x in gzip.decompress(path.read_bytes()).splitlines()]
        event = next(x for x in rows if x['kind']=='event')
        event['value']['input'] = -1
        invalid = self.root/'invalid.jsonl.gz'
        invalid.write_bytes(gzip.compress(('\n'.join(json.dumps(x) for x in rows)+'\n').encode()))
        with self.assertRaises(ValueError):self.y.receive(invalid)
        self.assertEqual(self.total(self.b), 0)


class WorkerTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(SyncWorker, 'Automatic sync worker is not implemented')
        self.tmp = tempfile.TemporaryDirectory(); self.root = Path(self.tmp.name)
        self.exe = self.root/'rclone.exe'; self.exe.touch()
        self.config = dict(enabled=True, executable=str(self.exe), config_file='',
                           remote='drive:TokenLedgerSync/v1', label='Laptop', interval=300)

    def tearDown(self):
        if hasattr(self,'tmp'):self.tmp.cleanup()

    def test_rejects_remote_root_or_destructive_path(self):
        for remote in ('drive:', 'drive:/', 'C:/local', 'drive:../folder', ':drive:path', 'drive:folder\\bad'):
            with self.subTest(remote=remote), self.assertRaises(ValueError):
                validate_config(dict(self.config, remote=remote))
        self.assertEqual(validate_config(self.config)['interval'], 300)

    def test_config_uses_argument_lists_and_noninteractive_bounded_copy(self):
        worker = SyncWorker(self.root, self.config, lambda x:None)
        command = worker.command('copyto', str(self.root/'file with spaces.gz'), 'drive:TokenLedgerSync/v1/id.gz')
        self.assertEqual(command[0], str(self.exe))
        self.assertIn(str(self.root/'file with spaces.gz'), command)
        self.assertIn('--ask-password=false', command)
        self.assertIn('--retries', command)
        self.assertNotIn('sync', command)

    def test_offline_failure_preserves_local_history_and_retries(self):
        (self.root/'pricing.json').write_text(json.dumps(BOOK))
        s = Store(self.root/'ledger.sqlite', PriceBook(BOOK))
        with s.db:s._put(Parser('claude','x').feed(claude()))
        s.close()
        worker = SyncWorker(self.root, self.config, lambda x:None)
        with patch.object(worker, 'transfer', side_effect=OSError('offline')):
            self.assertFalse(worker.cycle())
        status = json.loads((self.root/'sync-status.json').read_text())
        self.assertFalse(status['ok'])
        s = Store(self.root/'ledger.sqlite', PriceBook(BOOK))
        self.assertEqual(s.report(0,4102444800)['total']['tokens'],350);s.close()
        self.assertGreater(worker.retry_delay, 300)

    def test_worker_starts_once_and_stops_without_waiting_for_interval(self):
        import threading
        worker = SyncWorker(self.root, self.config, lambda x:None)
        ran = threading.Event()
        with patch.object(worker,'cycle',side_effect=lambda:ran.set() or True):
            worker.start();self.assertTrue(ran.wait(2));worker.stop()
        self.assertFalse(worker.thread.is_alive())
