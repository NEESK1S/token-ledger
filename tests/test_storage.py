import unittest
import tempfile
import json
from pathlib import Path
from test_core import claude, codex
from ledger.core import PriceBook
try:
    from ledger.storage import Store
except ImportError:
    Store=None

BOOK={'verified':'2026-10-30','models':{'claude-opus-5-5':{'input':4,'output':20,'cache_read':.2,'cache_write':5,'cache_write_long':8},'gpt-6.1-sol':{'input':2,'output':10,'cache_read':.1,'cache_write':2.5,'cache_write_long':5}}}


class StorageTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(Store,'Persistent ledger has not been implemented')
        self.tmp=tempfile.TemporaryDirectory()
        self.root=Path(self.tmp.name)
        self.book=PriceBook(BOOK)
        self.store=Store(self.root/'ledger.db',self.book)
        self.file=self.root/'session.jsonl'

    def tearDown(self):
        if hasattr(self,'store'): self.store.close(); self.tmp.cleanup()

    def write(self,records,mode='w',newline=True):
        with self.file.open(mode,encoding='utf-8',newline='\n') as f:
            f.write('\n'.join(json.dumps(x) for x in records)+ ('\n' if newline else ''))

    def total(self): return self.store.report(0,4102444800)['total']['tokens']

    def test_ingest_persists_and_unchanged_file_reads_zero_bytes(self):
        self.write([claude()]); self.store.ingest(self.file,'claude')
        self.assertEqual(self.total(),350)
        self.assertEqual(self.store.ingest(self.file,'claude')['bytes'],0)
        self.store.close(); self.store=Store(self.root/'ledger.db',self.book)
        self.assertEqual(self.total(),350)

    def test_partial_line_is_retried_after_append(self):
        self.write([claude()],newline=False)
        self.store.ingest(self.file,'claude'); self.assertEqual(self.total(),0)
        with self.file.open('a') as f:f.write('\n')
        self.store.ingest(self.file,'claude'); self.assertEqual(self.total(),350)

    def test_streamed_message_is_updated_once(self):
        self.write([claude(output=2)]); self.store.ingest(self.file,'claude')
        self.write([claude(output=20)],'a'); self.store.ingest(self.file,'claude')
        self.assertEqual(self.total(),350)
        self.assertEqual(self.store.report(0,4102444800)['total']['requests'],1)

    def test_deleted_source_does_not_delete_history(self):
        self.write([claude()]); self.store.ingest(self.file,'claude'); self.file.unlink()
        self.store.ingest(self.file,'claude'); self.assertEqual(self.total(),350)

    def test_copied_log_is_deduplicated(self):
        self.write([claude()]); self.store.ingest(self.file,'claude')
        copy=self.root/'copy.jsonl'; copy.write_bytes(self.file.read_bytes())
        self.store.ingest(copy,'claude'); self.assertEqual(self.total(),350)

    def test_truncated_file_replays_without_losing_previous_usage(self):
        self.write([claude(),claude(mid='m2')]); self.store.ingest(self.file,'claude')
        self.write([claude(mid='m3')]); self.store.ingest(self.file,'claude')
        self.assertEqual(self.total(),1050)

    def test_incremental_codex_state_survives_restart(self):
        self.write([{'type':'turn_context','payload':{'model':'gpt-6.1-sol'}},codex('2026-10-30T12:00:00Z',100,40,20)])
        self.store.ingest(self.file,'codex'); self.store.close()
        self.store=Store(self.root/'ledger.db',self.book)
        self.write([codex('2026-10-30T12:01:00Z',150,60,30)],'a')
        self.store.ingest(self.file,'codex'); self.assertEqual(self.total(),180)

    def test_unknown_prices_are_visible_as_missing(self):
        self.write([claude(model='not-a-model')]); self.store.ingest(self.file,'claude')
        r=self.store.report(0,4102444800)
        self.assertEqual(r['total']['unpriced'],1)
        self.assertEqual(r['total']['tokens'],350)

    def test_backup_restore_keeps_live_data_and_deduplicates(self):
        self.write([claude()]); self.store.ingest(self.file,'claude')
        backup=self.root/'backup.db'; self.store.backup(backup)
        self.write([claude(mid='m2')],'a'); self.store.ingest(self.file,'claude')
        self.store.restore(backup); self.store.restore(backup)
        self.assertEqual(self.total(),700)

    def test_export_does_not_include_prompt_content(self):
        e=claude();e['message']['content']=[{'text':'TOP SECRET PROMPT'}]
        self.write([e]);self.store.ingest(self.file,'claude')
        out=self.root/'export.csv';self.store.export(out,0,4102444800)
        self.assertNotIn('TOP SECRET',out.read_text())
        self.assertIn('claude-opus-5-5',out.read_text())

    def test_range_and_model_filters(self):
        self.write([claude(),claude(ts='2025-01-01T12:00:00Z',mid='old')]);self.store.ingest(self.file,'claude')
        self.assertEqual(self.store.report(1767225600,4102444800)['total']['tokens'],350)
        self.assertEqual(self.store.report(0,4102444800,model='nonexistent')['total']['tokens'],0)

    def test_bad_json_does_not_stop_later_usage(self):
        self.file.write_text('{broken\n',encoding='utf-8')
        self.write([claude()],'a');r=self.store.ingest(self.file,'claude')
        self.assertEqual(self.total(),350);self.assertEqual(r['errors'],1)

    def test_reprice_updates_known_model_without_reimport(self):
        self.write([claude()]);self.store.ingest(self.file,'claude')
        initial=self.store.report(0,4102444800)['total']['usd']
        data=json.loads(json.dumps(BOOK));data['models']['claude-opus-5-5']['output']=40
        self.store.reprice(PriceBook(data))
        self.assertAlmostEqual(self.store.report(0,4102444800)['total']['usd']-initial,.0004)

    def test_same_size_rewrite_after_prefix_is_reimported(self):
        import os
        self.write([{'padding':'x'*150},claude()]);self.store.ingest(self.file,'claude')
        old=self.file.stat()
        raw=self.file.read_bytes();changed=raw.replace(b'"m1"',b'"m2"')
        self.assertEqual(raw[:128],changed[:128])
        self.file.write_bytes(changed)
        os.utime(self.file,ns=(old.st_atime_ns,old.st_mtime_ns+10000000))
        self.store.ingest(self.file,'claude')
        self.assertEqual(self.total(),700)

    def test_compressed_archive_import_and_copy_dedup(self):
        import zstandard
        self.write([claude()]);self.store.ingest(self.file,'claude')
        archive=self.root/'archive.jsonl.zst'
        archive.write_bytes(zstandard.ZstdCompressor().compress(self.file.read_bytes()))
        self.store.ingest(archive,'claude');self.assertEqual(self.total(),350)
        self.assertEqual(self.store.ingest(archive,'claude')['bytes'],0)
        archive.write_bytes(zstandard.ZstdCompressor().compress((json.dumps(claude(mid='new'))+'\n').encode()))
        self.store.ingest(archive,'claude');self.assertEqual(self.total(),700)

    def test_concatenated_zstd_frames_preserve_both_records(self):
        import zstandard
        z=zstandard.ZstdCompressor();archive=self.root/'archive.jsonl.zst'
        archive.write_bytes(b''.join(z.compress((json.dumps(claude(mid=m))+'\n').encode()) for m in ['m1','m2']))
        self.store.ingest(archive,'claude');self.assertEqual(self.total(),700)

if __name__=='__main__':unittest.main()
