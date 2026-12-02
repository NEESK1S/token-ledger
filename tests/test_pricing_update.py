import json
import tempfile
import unittest
from pathlib import Path

from ledger.core import Parser, PriceBook
from ledger.storage import Store
from test_core import claude, codex


class PricingUpdateTests(unittest.TestCase):
    def setUp(self):
        self.book = PriceBook(json.loads(
            (Path(__file__).parents[1] / 'ledger' / 'pricing.json').read_text()))

    def test_fable_52_prices_each_category_and_dated_snapshot(self):
        for model in ('claude-fable-5-2', 'claude-fable-5-2-20261109', 'claude-mythos-5-2'):
            with self.subTest(model=model):
                record = claude(model=model)
                record['message']['usage']['speed'] = 'standard'
                event = Parser('claude', 'file').feed(record)
                # 100 input, 200 cache reads, 10 short writes, 20 long writes, 20 output.
                self.assertEqual(self.book.cost(event), .00206)

    def test_verified_claude_fast_mode_prices_cache_and_output(self):
        for model, expected in (('claude-fable-5-2', .00412),
                                ('claude-mythos-5-2', .00412),
                                ('claude-opus-5-5', .00210),
                                ('claude-opus-5', .002725),
                                ('claude-opus-4-8', .002725)):
            with self.subTest(model=model):
                record = claude(model=model)
                record['message']['usage']['speed'] = 'fast'
                self.assertEqual(self.book.cost(Parser('claude', 'file').feed(record)), expected)

    def test_per_turn_effort_overrides_request_default_and_does_not_leak(self):
        parser = Parser('claude', 'file')
        record = claude(model='claude-fable-5-2')
        record.update(effort='high', perTurnEffort='medium')
        self.assertEqual(parser.feed(record).effort, 'medium')
        record['perTurnEffort'] = None
        self.assertEqual(parser.feed(record).effort, 'high')
        record.pop('effort')
        self.assertEqual(parser.feed(record).effort, 'unknown')

    def test_recorded_effort_does_not_reprice_identical_tokens(self):
        for effort in ('low', 'medium', 'high', 'xhigh', 'max', None):
            with self.subTest(effort=effort):
                record = claude(model='claude-fable-5-2')
                record['perTurnEffort'] = effort
                event = Parser('claude', 'file').feed(record)
                self.assertEqual(self.book.cost(event), .00206)

    def test_actual_response_model_wins_over_requested_and_advisor_models(self):
        record = claude(model='claude-sonnet-5-5')
        record.update(requestedModel='claude-fable-5-2', advisorModel='claude-fable-5-2')
        event = Parser('claude', 'file').feed(record)
        self.assertEqual(event.model, 'claude-sonnet-5-5')
        self.assertEqual(self.book.cost(event), .000525)

    def test_codex_model_and_effort_switch_apply_only_to_subsequent_usage(self):
        parser = Parser('codex', 'file')
        parser.feed(dict(type='turn_context', payload=dict(model='gpt-6.1-sol', effort='high')))
        first = parser.feed(codex('2026-11-11T12:00:00Z', 100, 40, 20))
        parser.feed(dict(type='turn_context', payload=dict(model='gpt-6-astra', effort='low')))
        second = parser.feed(codex('2026-11-11T12:01:00Z', 200, 80, 40))
        self.assertEqual((first.model, first.effort), ('gpt-6.1-sol', 'high'))
        self.assertEqual((second.model, second.effort), ('gpt-6-astra', 'low'))
        self.assertAlmostEqual(self.book.cost(first), .000324)
        self.assertAlmostEqual(self.book.cost(second), .00164)

    def test_unknown_model_or_unsupported_speed_remains_unpriced(self):
        for model, speed in (('claude-fable-99', 'standard'), ('claude-fable-5-2', 'turbo'),
                             ('claude-sonnet-5-5', 'fast')):
            record = claude(model=model)
            record['message']['usage']['speed'] = speed
            self.assertIsNone(self.book.cost(Parser('claude', 'file').feed(record)))


class MetadataStorageTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.book = PriceBook(json.loads(
            (Path(__file__).parents[1] / 'ledger' / 'pricing.json').read_text()))
        self.store = Store(self.root / 'ledger.sqlite', self.book)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_partial_stream_update_preserves_known_model_effort_and_speed(self):
        parser = Parser('claude', 'file')
        record = claude(output=2)
        record['effort'] = 'high'
        record['message']['usage']['speed'] = 'fast'
        self.store._put(parser.feed(record))
        record = claude(output=20)
        record['message'].pop('model')
        self.store._put(parser.feed(record))
        row = self.store.db.execute('SELECT * FROM events').fetchone()
        self.assertEqual((row['model'], row['effort'], row['tier'], row['output']),
                         ('claude-opus-5-5', 'high', 'fast', 20))
        self.assertNotIn('standard-tier-assumed', row['flags'])
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM events').fetchone()[0], 1)

    def test_new_explicit_metadata_can_correct_an_earlier_stream_chunk(self):
        parser = Parser('claude', 'file')
        record = claude(output=2)
        record['effort'] = 'high'
        self.store._put(parser.feed(record))
        record.update(perTurnEffort='low')
        record['message']['usage']['speed'] = 'fast'
        record['message']['usage']['output_tokens'] = 20
        self.store._put(parser.feed(record))
        row = self.store.db.execute('SELECT * FROM events').fetchone()
        self.assertEqual((row['effort'], row['tier']), ('low', 'fast'))

    def test_old_checkpoint_reimports_effort_once_without_losing_missing_history(self):
        record = claude(model='claude-fable-5-2')
        record.update(effort='high', perTurnEffort='medium')
        path = self.root / 'source.jsonl'
        path.write_text(json.dumps(record) + '\n')
        self.store.ingest(path, 'claude')
        retained = Parser('claude', 'missing-file').feed(claude(mid='retained'))
        with self.store.db:
            self.store._put(retained)
            self.store.db.execute("UPDATE events SET effort='high' WHERE model='claude-fable-5-2'")
            row = self.store.db.execute('SELECT state FROM files').fetchone()
            state = json.loads(row[0]); state['parser_version'] = 2
            self.store.db.execute('UPDATE files SET state=?', (json.dumps(state),))
        result = self.store.ingest(path, 'claude')
        self.assertGreater(result['bytes'], 0)
        effort = self.store.db.execute("SELECT effort FROM events WHERE model='claude-fable-5-2'").fetchone()[0]
        self.assertEqual(effort, 'medium')
        self.assertEqual(self.store.db.execute('SELECT count(*) FROM events').fetchone()[0], 2)
        self.assertEqual(self.store.ingest(path, 'claude')['bytes'], 0)

    def test_price_reload_values_retained_fable_usage_without_source_logs(self):
        old = dict(self.book.data)
        old['models'] = {k:v for k,v in self.book.models.items() if k != 'claude-fable-5-2'}
        self.store.book = PriceBook(old)
        with self.store.db:
            self.store._put(Parser('claude', 'deleted-file').feed(claude(model='claude-fable-5-2')))
        self.assertIsNone(self.store.db.execute('SELECT cost_nano FROM events').fetchone()[0])
        self.store.reprice(self.book)
        self.assertEqual(self.store.db.execute('SELECT cost_nano FROM events').fetchone()[0], 2060000)
