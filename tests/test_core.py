import unittest
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
try:
    from ledger.core import Parser, PriceBook, period_bounds
except ImportError:
    Parser = PriceBook = period_bounds = None


def codex(ts, i, c, o, r=0, w=0):
    return {'type':'event_msg','timestamp':ts,'payload':{'type':'token_count','info':{'total_token_usage':{'input_tokens':i,'cached_input_tokens':c,'cache_write_input_tokens':w,'output_tokens':o,'reasoning_output_tokens':r}}}}

def claude(ts='2026-10-30T12:00:00Z', output=20, model='claude-opus-5-5', mid='m1'):
    return {'type':'assistant','timestamp':ts,'sessionId':'s1','requestId':'r1','message':{'id':mid,'model':model,'usage':{'input_tokens':100,'cache_read_input_tokens':200,'cache_creation_input_tokens':30,'cache_creation':{'ephemeral_5m_input_tokens':10,'ephemeral_1h_input_tokens':20},'output_tokens':output,'output_tokens_details':{'thinking_tokens':5}}}}


class CoreTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(Parser, 'Token parser has not been implemented')
        self.p=Parser('codex','file-id')
        self.p.feed({'type':'session_meta','payload':{'id':'s1'}})
        self.p.feed({'type':'turn_context','payload':{'model':'gpt-6.1-sol','effort':'high','turn_id':'turn1'}})

    def test_codex_deltas_exclude_nested_cache_and_reasoning(self):
        a=self.p.feed(codex('2026-10-30T12:00:00Z',100,40,20,5))
        b=self.p.feed(codex('2026-10-30T12:01:00Z',150,60,30,7))
        self.assertEqual((a.input,a.cache_read,a.output,a.reasoning,a.total),(60,40,20,5,120))
        self.assertEqual((b.input,b.cache_read,b.output,b.reasoning,b.total),(30,20,10,2,60))
        self.assertEqual((b.model,b.effort),('gpt-6.1-sol','high'))

    def test_repeated_snapshot_does_not_add_usage(self):
        r=codex('2026-10-30T12:00:00Z',100,40,20)
        self.p.feed(r)
        self.assertIsNone(self.p.feed(r))

    def test_counter_reset_is_a_new_usage_segment(self):
        self.p.feed(codex('2026-10-30T12:00:00Z',100,40,20))
        e=self.p.feed(codex('2026-10-30T12:01:00Z',30,10,5))
        self.assertEqual(e.total,35)

    def test_parser_state_roundtrip_preserves_delta_and_model(self):
        self.p.feed(codex('2026-10-30T12:00:00Z',100,40,20))
        p=Parser('codex','file-id',self.p.state)
        self.assertEqual(p.feed(codex('2026-10-30T12:01:00Z',150,60,30)).total,60)

    def test_claude_cache_categories_are_disjoint(self):
        e=Parser('claude','x').feed(claude())
        self.assertEqual((e.input,e.cache_read,e.cache_write,e.cache_write_long,e.output,e.total),(100,200,10,20,20,350))
        self.assertEqual(e.effort,'unknown')

    def test_claude_stream_updates_have_same_key(self):
        p=Parser('claude','x')
        self.assertEqual(p.feed(claude(output=2)).key,p.feed(claude(output=20)).key)

    def test_invalid_timestamp_is_not_assigned_to_today(self):
        self.assertIsNone(Parser('claude','x').feed(claude(ts='bad')))

    def test_synthetic_messages_do_not_count(self):
        self.assertIsNone(Parser('claude','x').feed(claude(model='<synthetic>')))

    def test_fork_replayed_codex_event_has_stable_key(self):
        p=Parser('codex','other-path')
        p.feed({'type':'session_meta','payload':{'id':'fork'}})
        p.feed({'type':'turn_context','payload':{'model':'gpt-6.1-sol','effort':'high','turn_id':'turn1'}})
        r=codex('2026-10-30T12:00:00Z',100,40,20)
        self.assertEqual(self.p.feed(r).key,p.feed(r).key)

    def test_price_uses_disjoint_categories(self):
        book=PriceBook({'verified':'2026-10-30','models':{'claude-opus-5-5':{'input':4,'output':20,'cache_read':.2,'cache_write':5,'cache_write_long':8}}})
        e=Parser('claude','x').feed(claude())
        self.assertAlmostEqual(book.cost(e),.00105)

    def test_unknown_model_is_unpriced(self):
        self.assertIsNone(PriceBook({'models':{}}).cost(Parser('claude','x').feed(claude())))

    def test_effort_does_not_multiply_price(self):
        e=self.p.feed(codex('2026-10-30T12:00:00Z',100,40,20))
        book=PriceBook({'models':{'gpt-6.1-sol':{'input':2,'output':10,'cache_read':.1,'cache_write':2.5,'cache_write_long':5}}})
        self.assertAlmostEqual(book.cost(e),.000324)

    def test_nonfinite_price_is_rejected(self):
        for invalid in [float('nan'),float('inf')]:
            with self.assertRaises(ValueError):
                PriceBook({'models':{'x':dict(input=invalid,output=1,cache_read=1,cache_write=1,cache_write_long=1)}})

    def test_unverified_rate_only_prevents_pricing_when_category_used(self):
        book=PriceBook({'models':{'gpt-6.1-sol':dict(input=2,output=10,cache_read=.1,cache_write=None,cache_write_long=None)}})
        e=self.p.feed(codex('2026-10-30T12:00:00Z',100,40,20))
        self.assertAlmostEqual(book.cost(e),.000324)
        e.cache_write=1;self.assertIsNone(book.cost(e))

    def test_unknown_claude_speed_is_marked_as_assumed(self):
        self.assertIn('standard-tier-assumed',Parser('claude','x').feed(claude()).flags)

    def test_calendar_month_and_week(self):
        now=datetime(2026,10,30,18,tzinfo=timezone.utc)
        a,b=period_bounds('This month',now,'America/New_York')
        self.assertEqual(datetime.fromtimestamp(a,timezone.utc).isoformat(),'2026-10-01T04:00:00+00:00')
        a,b=period_bounds('This week',now,'America/New_York')
        self.assertEqual(datetime.fromtimestamp(a,timezone.utc).isoformat(),'2026-10-26T04:00:00+00:00')

    def test_daylight_saving_day_has_25_hours(self):
        now=datetime(2026,11,1,23,tzinfo=ZoneInfo('America/New_York'))
        a,b=period_bounds('Today',now,'America/New_York')
        self.assertEqual(b-a,25*3600)

    def test_full_year_and_lifetime(self):
        now=datetime(2026,10,30,tzinfo=timezone.utc)
        a,b=period_bounds('Year',now,'America/New_York',year=2024)
        self.assertEqual((b-a)/86400,366)
        self.assertEqual(period_bounds('All time',now,'America/New_York')[0],0)

if __name__=='__main__': unittest.main()
