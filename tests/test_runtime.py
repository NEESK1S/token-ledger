import json
from pathlib import Path
import tempfile
import unittest
from test_core import claude
try:
    from ledger.runtime import Instance, scan, main
except ImportError:
    Instance=scan=main=None
try:
    from ledger.runtime import run_ui
except ImportError:
    run_ui=None


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(Instance,'Launcher has not been implemented')
        self.tmp=tempfile.TemporaryDirectory();self.path=Path(self.tmp.name)

    def tearDown(self):
        if hasattr(self,'tmp'):self.tmp.cleanup()

    def test_second_instance_signals_first_without_opening_database(self):
        first=Instance(self.path);second=Instance(self.path)
        try:
            self.assertTrue(first.acquire());self.assertFalse(second.acquire())
            second.signal('show');self.assertEqual(first.consume(),'show')
            self.assertIsNone(first.consume())
        finally:first.close();second.close()
        third=Instance(self.path)
        try:self.assertTrue(third.acquire())
        finally:third.close()

    def test_headless_scan_imports_and_second_scan_reads_zero_bytes(self):
        source=self.path/'logs';source.mkdir()
        (source/'a.jsonl').write_text(json.dumps(claude())+'\n')
        data=self.path/'data'
        r=scan(data,[('claude',str(source))])
        self.assertEqual(r['total']['tokens'],350)
        self.assertGreater(r['scan']['bytes'],0)
        self.assertEqual(scan(data,[('claude',str(source))])['scan']['bytes'],0)

    def test_cli_scan_writes_requested_report(self):
        source=self.path/'logs';source.mkdir()
        (source/'a.jsonl').write_text(json.dumps(claude())+'\n')
        sources=self.path/'sources.json';sources.write_text(json.dumps([['claude',str(source)]]))
        report=self.path/'report.json'
        result=main(['--data-dir',str(self.path/'data'),'--sources',str(sources),'--scan','--report',str(report)])
        self.assertEqual(result,0)
        self.assertEqual(json.loads(report.read_text())['total']['tokens'],350)

    def test_ui_loop_yields_between_event_batches_and_stops_on_close(self):
        from types import SimpleNamespace
        self.assertIsNotNone(run_ui,'Bounded UI event loop has not been implemented')
        for state,minimum in [('normal',.08),('withdrawn',.25)]:
            updates=[];delays=[]
            app=SimpleNamespace(closed=False,root=SimpleNamespace(update=lambda:updates.append(1),state=lambda:state))
            def sleep(delay):
                delays.append(delay)
                if len(delays)==3:app.closed=True
            run_ui(app,sleep)
            self.assertEqual(len(updates),3)
            self.assertTrue(all(x>=minimum for x in delays))

    def test_background_second_launch_does_not_reopen_popup(self):
        first=Instance(self.path)
        try:
            self.assertTrue(first.acquire())
            self.assertEqual(main(['--data-dir',str(self.path),'--background']),0)
            self.assertIsNone(first.consume())
            self.assertEqual(main(['--data-dir',str(self.path)]),0)
            self.assertEqual(first.consume(),'show')
        finally:first.close()

    def test_startup_switch_uses_packaged_executable_and_correct_data_directory(self):
        from unittest.mock import patch
        with patch('ledger.runtime.sys.frozen',True,create=True),patch('ledger.startup.Startup') as startup:
            self.assertEqual(main(['--data-dir',str(self.path),'--enable-startup']),0)
            self.assertEqual(startup.call_args.args[1],self.path)
            startup.return_value.configure.assert_called_once_with(True)

if __name__=='__main__':unittest.main()
