import json
import tempfile
import unittest
from pathlib import Path
from test_core import codex
from test_storage import BOOK
from ledger.core import Parser,PriceBook
from ledger.storage import Store

T='2026-10-30T12:00:'
def usage(id='r1',i=300,o=30,second='02',**kw):
    return dict(type='token_usage_record',timestamp=T+second+'Z',payload=dict(response_id=id,usage=dict(input_tokens=i,output_tokens=o),**kw))
def marker(id='r1'):return dict(type='compacted',payload=dict(compaction_response_id=id))
def context(turn='turn1'):return dict(type='turn_context',payload=dict(model='gpt-6.1-sol',effort='high',turn_id=turn))
def meta(id,parent=None):return dict(type='session_meta',timestamp=T+'10Z',payload=dict(id=id,forked_from_id=parent))

class AccountingV2(unittest.TestCase):
    def setUp(self):self.p=Parser('codex','file');self.p.feed(context())
    def test_remote_compaction_pair_either_order_and_persisted_state(self):
        for lines in [[usage(),marker()],[marker(),usage()]]:
            p=Parser('codex','file');p.feed(context());p.feed(lines[0]);p=Parser('codex','file',json.loads(json.dumps(p.state)))
            e=p.feed(lines[1]);self.assertIsNotNone(e);self.assertEqual(e.total,330)
            self.assertIsNone(p.feed(marker()));self.assertIsNone(p.feed(usage()))
    def test_unmatched_usage_record_is_not_an_extra_charge(self):
        self.assertIsNone(self.p.feed(usage()))
        self.assertIsNone(self.p.feed(marker('different')))
    def test_local_compaction_covered_by_counter_is_not_added_again(self):
        self.p.feed(codex(T+'01Z',100,0,20));self.p.feed(usage())
        self.assertEqual(self.p.feed(codex(T+'03Z',400,0,50)).total,330)
        self.assertIsNone(self.p.feed(marker()))
    def test_thread_total_proves_compaction_was_already_counted(self):
        self.p.feed(usage(thread_token_usage=dict(input_tokens=400,output_tokens=50)))
        self.p.feed(codex(T+'03Z',400,0,50));self.assertIsNone(self.p.feed(marker()))
    def test_explicit_request_model_does_not_change_turn_model(self):
        self.p.feed(marker());e=self.p.feed(usage(model='gpt-5.5'))
        self.assertIsNotNone(e);self.assertEqual(e.model,'gpt-5.5')
        self.assertEqual(self.p.feed(codex(T+'04Z',100,0,10)).model,'gpt-6.1-sol')
    def test_last_request_usage_wins_over_aggregate_jump(self):
        self.p.feed(codex(T+'01Z',100,0,20))
        r=codex(T+'03Z',1000,0,100);r['payload']['info']['last_token_usage']=dict(input_tokens=80,output_tokens=10)
        self.assertEqual(self.p.feed(r).total,90)
        self.assertIsNone(self.p.feed(r))
    def test_request_only_record_is_supported(self):
        r=codex(T+'03Z',0,0,0);r['payload']['info']={'last_token_usage':{'input_tokens':40,'output_tokens':5}}
        self.assertEqual(self.p.feed(r).total,45)
    def test_counter_detail_drop_does_not_reset_all_usage(self):
        self.p.feed(codex(T+'01Z',100,40,20,5))
        self.assertEqual(self.p.feed(codex(T+'02Z',120,30,25,0)).total,25)

    def test_compaction_cache_aliases_preserve_billable_categories(self):
        self.p.feed(marker())
        r=usage();r['payload']['usage'].update(cache_read_input_tokens=200,cache_creation_input_tokens=30)
        e=self.p.feed(r)
        self.assertEqual((e.input,e.cache_read,e.cache_write,e.total),(70,200,30,330))
    def test_nested_thread_settings_speed_is_used(self):
        self.p.feed(dict(type='event_msg',payload=dict(type='thread_settings_applied',thread_settings=dict(service_tier='fast'))))
        self.assertEqual(self.p.feed(codex(T+'01Z',100,0,20)).tier,'fast')
    def test_first_session_meta_owns_log(self):
        self.p.feed(meta('child','parent'));self.p.feed(meta('parent'))
        self.assertEqual(self.p.feed(codex(T+'11Z',100,0,20)).session,'child')

class StorageV2(unittest.TestCase):
    def setUp(self):
        self.tmp=tempfile.TemporaryDirectory();self.root=Path(self.tmp.name);self.s=Store(self.root/'db',PriceBook(BOOK))
    def tearDown(self):self.s.close();self.tmp.cleanup()
    def ingest(self,name,lines,append=False):
        with (self.root/name).open('a' if append else 'w') as f:f.write(''.join(json.dumps(x)+'\n' for x in lines))
        self.s.ingest(self.root/name,'codex')
    def total(self):return self.s.report(0,4102444800)['total']['tokens']
    def test_compaction_copied_across_logs_counts_once(self):
        for name in ['one.jsonl','two.jsonl']:self.ingest(name,[context(),usage(),marker()])
        self.assertEqual(self.total(),330)
    def test_parent_counter_coverage_removes_child_compaction_even_when_parent_imported_last(self):
        self.ingest('child.jsonl',[context(),usage(),marker()])
        self.ingest('parent.jsonl',[context(),codex(T+'01Z',100,0,20),usage(),codex(T+'03Z',400,0,50),marker()])
        self.assertEqual(self.total(),450)
    def test_rewritten_fork_prefix_skipped_but_child_delta_retained_in_either_import_order(self):
        parent=[meta('parent'),context(),codex(T+'01Z',100,0,20)]
        child=[meta('child','parent'),meta('parent'),context(),codex(T+'10.010Z',100,0,20),context('childturn'),codex(T+'15Z',150,0,30)]
        self.ingest('child.jsonl',child);self.ingest('parent.jsonl',parent)
        self.assertEqual(self.total(),180)
        r=self.s.report(0,4102444800,session='child');self.assertEqual(r['total']['tokens'],60)
    def test_upgrade_reparses_old_checkpoints_and_can_correct_overcount(self):
        path=self.root/'legacy.jsonl'
        self.ingest(path.name,[context(),codex(T+'01Z',100,0,20)])
        with self.s.db:
            self.s.db.execute('UPDATE events SET input=900')
            self.s.db.execute("UPDATE files SET state=replace(state,?,?)",(f'\"parser_version\": {Parser.VERSION}','\"parser_version\": 1'))
        self.s.ingest(path,'codex');self.assertEqual(self.total(),120)

    def test_identical_timestamp_replay_keeps_parent_ownership(self):
        self.ingest('parent.jsonl',[meta('parent'),context(),codex(T+'01Z',100,0,20)])
        self.ingest('child.jsonl',[meta('child','parent'),context(),codex(T+'01Z',100,0,20)])
        self.assertEqual(self.s.report(0,4102444800,session='parent')['total']['tokens'],120)
        self.assertEqual(self.s.report(0,4102444800,session='child')['total']['tokens'],0)

    def test_corrections_survive_backup_restore_and_restart(self):
        self.ingest('child.jsonl',[context(),usage(),marker()])
        backup=self.root/'backup';self.s.backup(backup)
        self.ingest('parent.jsonl',[context(),codex(T+'01Z',100,0,20),usage(),codex(T+'03Z',400,0,50),marker()])
        self.s.close();self.s=Store(self.root/'db',PriceBook(BOOK));self.s.restore(backup)
        self.assertEqual(self.total(),450)

    def test_schema_upgrade_preserves_a_backup(self):
        self.ingest('one.jsonl',[context(),codex(T+'01Z',100,0,20)])
        self.s.db.execute('PRAGMA user_version=1');self.s.close()
        self.s=Store(self.root/'db',PriceBook(BOOK))
        self.assertTrue((self.root/'backups'/'before-accounting-v2.sqlite').exists())
        self.assertEqual(self.total(),120)

    def test_reparse_removes_legacy_phantom_from_detail_only_drop(self):
        lines=[context(),codex(T+'01Z',100,40,20),codex(T+'02Z',100,30,20)]
        self.ingest('legacy.jsonl',lines)
        p=Parser('codex','x');p.feed(context());phantom=p.feed(lines[2])
        with self.s.db:
            self.s._put(phantom)
            self.s.db.execute("UPDATE files SET state=replace(state,?,?)",(f'\"parser_version\": {Parser.VERSION}','\"parser_version\": 1'))
        self.s.ingest(self.root/'legacy.jsonl','codex')
        self.assertEqual(self.total(),120)

if __name__=='__main__':unittest.main()
