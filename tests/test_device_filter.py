import csv
import gzip
import inspect
import json
import shutil
import tempfile
import unittest
from unittest.mock import patch
from pathlib import Path

from ledger.core import Parser, PriceBook
from ledger.storage import Store
from ledger.sync import Exchange, SyncWorker
from test_core import claude
from test_storage import BOOK


class DeviceFilterTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.a = Store(self.root/'a.sqlite', PriceBook(BOOK))
        self.b = Store(self.root/'b.sqlite', PriceBook(BOOK))
        self.x = Exchange(self.a, self.root/'a', 'Personal laptop')
        self.y = Exchange(self.b, self.root/'b', 'Lab PC')

    def tearDown(self):
        self.a.close(); self.b.close(); self.tmp.cleanup()

    def add(self, store, mid, output=20, model=None):
        record = claude(mid=mid, output=output)
        if model: record['message']['model'] = model
        with store.db: store._put(Parser('claude','fixture').feed(record))

    def filtered(self, store, device):
        self.assertIn('device', inspect.signature(store.report).parameters,
                      'Reports do not support computer filtering yet')
        return store.report(0,4102444800,device=device)

    def test_device_tokens_costs_and_combined_deduplicate_shared_events(self):
        self.add(self.a,'shared'); self.add(self.a,'laptop')
        self.add(self.b,'shared'); self.add(self.b,'lab',40)
        self.x.receive(self.y.export()); self.y.receive(self.x.export())
        local=self.filtered(self.a,'local'); remote=self.filtered(self.a,self.y.device)
        combined=self.a.report(0,4102444800)
        self.assertEqual(local['total']['tokens'],700)
        self.assertEqual(remote['total']['tokens'],720)
        self.assertEqual(combined['total']['tokens'],1070)
        self.assertAlmostEqual(local['total']['usd'],.0021)
        self.assertAlmostEqual(remote['total']['usd'],.0025)
        self.assertAlmostEqual(combined['total']['usd'],.00355)
        self.assertEqual(local['recorded'],2)
        self.assertEqual(remote['recorded'],2)
        self.assertEqual(sum(v['claude'] for v in remote['days'].values()),720)
        self.assertEqual(self.filtered(self.b,self.x.device)['total'],local['total'])

    def test_device_selection_limits_csv_and_preserves_unknown_costs(self):
        self.add(self.a,'local'); self.add(self.b,'remote',model='unpublished-model')
        self.x.receive(self.y.export())
        report=self.filtered(self.a,self.y.device)
        self.assertEqual(report['total']['unpriced'],1)
        self.assertEqual(report['total']['tokens'],350)
        path=self.root/'lab.csv';self.a.export(path,0,4102444800,device=self.y.device)
        with path.open(encoding='utf-8-sig',newline='') as f: rows=list(csv.DictReader(f))
        self.assertEqual(len(rows),1);self.assertEqual(rows[0]['model'],'unpublished-model')
        self.assertEqual(self.filtered(self.a,'missing-device')['total']['tokens'],0)

    def test_old_synced_history_backfills_attribution_without_replaying_stale_counts(self):
        self.add(self.b,'stream',2);base=self.y.export();self.x.receive(base)
        self.add(self.b,'stream',20);delta=self.y.export();self.x.receive(delta)
        before=self.a.report(0,4102444800)['total']
        self.assertTrue(self.a.db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_sources'").fetchone(),
                        'Per-computer attribution is not retained yet')
        with self.a.db:
            self.a.db.execute('DELETE FROM sync_sources')
            self.a.db.execute('DELETE FROM sync_source_revisions')
        self.assertEqual(self.x.receive(base),0)
        self.assertEqual(self.a.report(0,4102444800)['total'],before)
        self.assertEqual(self.x.receive(delta),0)
        self.assertEqual(self.filtered(self.a,self.y.device)['total']['tokens'],350)
        self.assertEqual(self.x.receive(base),0)
        self.assertEqual(self.x.receive(delta),0)
        self.assertEqual(self.a.db.execute('SELECT count(*) FROM sync_sources').fetchone()[0],1)

    def test_corrupt_backfill_rolls_back_device_attribution(self):
        self.add(self.b,'one');base=self.y.export();self.x.receive(base)
        self.assertTrue(self.a.db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_sources'").fetchone(),
                        'Per-computer attribution is not retained yet')
        with self.a.db:
            self.a.db.execute('DELETE FROM sync_sources')
            self.a.db.execute('DELETE FROM sync_source_revisions')
        rows=gzip.decompress(base.read_bytes()).splitlines()
        broken=self.root/'broken.gz';broken.write_bytes(gzip.compress(b'\n'.join(rows[:-1])+b'\n'))
        with self.assertRaises(ValueError):self.x.receive(broken)
        self.assertEqual(self.a.db.execute('SELECT count(*) FROM sync_sources').fetchone()[0],0)
        self.assertEqual(self.filtered(self.a,'local')['total']['tokens'],0)

    def test_suppressed_remote_records_disappear_from_device_totals(self):
        self.add(self.b,'one');self.x.receive(self.y.export())
        self.assertEqual(self.filtered(self.a,self.y.device)['total']['tokens'],350)
        with self.b.db:
            key=self.b.db.execute('SELECT key FROM events').fetchone()[0]
            self.b._suppress(key,'fork-replay')
        self.x.receive(self.y.export())
        self.assertEqual(self.filtered(self.a,self.y.device)['total']['tokens'],0)

    def test_device_labels_and_attribution_survive_restart(self):
        self.add(self.a,'laptop');self.add(self.b,'lab');self.x.export();self.x.receive(self.y.export())
        self.assertTrue(hasattr(self.a,'devices'),'Computer choices have not been implemented')
        expected=[{'id':'local','label':'Personal laptop'},{'id':self.y.device,'label':'Lab PC'}]
        self.assertEqual(self.a.devices(),expected)
        self.a.close();self.a=Store(self.root/'a.sqlite',PriceBook(BOOK))
        self.assertEqual(self.a.devices(),expected)
        self.assertEqual(self.filtered(self.a,self.y.device)['total']['tokens'],350)

    def test_cached_history_attribution_is_available_even_when_drive_is_offline(self):
        self.add(self.b,'cached');packet=self.y.export();self.x.receive(packet)
        with self.a.db:
            self.a.db.execute('DELETE FROM sync_sources')
            self.a.db.execute('DELETE FROM sync_source_revisions')
        data=self.root/'worker';data.mkdir();self.a.backup(data/'ledger.sqlite')
        (data/'pricing.json').write_text(json.dumps(BOOK))
        inbox=data/'sync/inbox';inbox.mkdir(parents=True);shutil.copy2(packet,inbox/packet.name)
        exe=self.root/'rclone.exe';exe.touch()
        worker=SyncWorker(data,dict(executable=str(exe),remote='drive:TokenLedgerSync/v1',label='Personal laptop'),lambda x:None)
        with patch.object(worker,'transfer',side_effect=OSError('offline')):self.assertFalse(worker.cycle())
        migrated=Store(data/'ledger.sqlite',PriceBook(BOOK))
        try:self.assertEqual(self.filtered(migrated,self.y.device)['total']['tokens'],350)
        finally:migrated.close()

    def test_backup_restore_preserves_remote_membership_on_same_computer(self):
        self.add(self.a,'local');self.add(self.b,'remote');self.x.receive(self.y.export())
        backup=self.root/'backup.sqlite';self.a.backup(backup)
        self.a.restore(backup)
        self.assertEqual(self.filtered(self.a,'local')['total']['tokens'],350)
        self.assertEqual(self.filtered(self.a,self.y.device)['total']['tokens'],350)

    def test_restore_into_fresh_ledger_keeps_remote_computer_choice(self):
        self.add(self.a,'local');self.add(self.b,'remote');self.x.receive(self.y.export())
        backup=self.root/'backup.sqlite';self.a.backup(backup)
        restored=Store(self.root/'restored.sqlite',PriceBook(BOOK))
        try:
            restored.restore(backup)
            self.assertIn({'id':self.y.device,'label':'Lab PC'},restored.devices())
            self.assertEqual(self.filtered(restored,self.y.device)['total']['tokens'],350)
            self.assertEqual(self.filtered(restored,'local')['total']['tokens'],350)
        finally:restored.close()

