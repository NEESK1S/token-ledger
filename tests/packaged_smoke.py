"""Exercise the actual executable; all writes use a temporary fixture directory."""
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
import psutil

EXE=Path(sys.argv.pop(1)).resolve()
METRICS=Path(sys.argv.pop(1)).resolve()
SEED=Path(sys.argv.pop(1)).resolve()
BACKGROUND='--background' in sys.argv
if BACKGROUND:sys.argv.remove('--background')


class PackagedSmoke(unittest.TestCase):
    def test_packaged_import_append_idle_and_restart(self):
        with tempfile.TemporaryDirectory() as folder:
            root=Path(folder);logs=root/'logs';logs.mkdir();data=root/'data';data.mkdir()
            shutil.copyfile(SEED,data/'ledger.sqlite')
            sources=root/'sources.json';sources.write_text(json.dumps([['claude',str(logs)]]))
            log=logs/'fixture.jsonl'
            def event(mid):
                return dict(type='assistant',timestamp='2026-10-30T16:00:00Z',sessionId='packaged-smoke',requestId=mid,
                            message=dict(id=mid,model='claude-opus-5-5',usage=dict(input_tokens=100,output_tokens=20,cache_read_input_tokens=200,speed='standard')))
            log.write_text(json.dumps(event('smoke1'))+'\n')
            def records():
                con=sqlite3.connect(data/'ledger.sqlite',timeout=2)
                try:return con.execute("SELECT COUNT(*) FROM events WHERE session='packaged-smoke'").fetchone()[0]
                finally:con.close()
            def await_records(n):
                deadline=time.monotonic()+15
                while time.monotonic()<deadline:
                    self.assertIsNone(process.poll(),'Executable exited unexpectedly')
                    if records()==n:return
                    time.sleep(.05)
                self.fail('Packaged watcher did not import fixture')
            start=time.perf_counter()
            process=subprocess.Popen([str(EXE),'--data-dir',str(data),'--sources',str(sources)]+(['--background'] if BACKGROUND else []))
            metrics={'mode':'background' if BACKGROUND else 'visible'}
            try:
                await_records(1);metrics['startup_to_first_import_seconds']=round(time.perf_counter()-start,3)
                p=psutil.Process(process.pid)
                time.sleep(2)
                before=p.cpu_times();began=time.perf_counter();max_rss=0;max_private=0
                while time.perf_counter()-began<30:
                    m=p.memory_info();max_rss=max(max_rss,m.rss);max_private=max(max_private,getattr(m,'private',0))
                    time.sleep(.2)
                after=p.cpu_times();elapsed=time.perf_counter()-began
                metrics.update(idle_sample_seconds=round(elapsed,3),idle_cpu_one_core_percent=round(100*(after.user+after.system-before.user-before.system)/elapsed,4),
                               max_working_set_mib=round(max_rss/1048576,2),max_private_mib=round(max_private/1048576,2))
                self.assertLess(max_rss,250*1048576)
                self.assertLess(metrics['idle_cpu_one_core_percent'],5)
                start=time.perf_counter()
                with log.open('a') as f:f.write(json.dumps(event('smoke2'))+'\n')
                await_records(2);metrics['append_to_ledger_seconds']=round(time.perf_counter()-start,3)
                self.assertLess(metrics['append_to_ledger_seconds'],5)
                second=subprocess.run([str(EXE),'--data-dir',str(data)]+(['--background'] if BACKGROUND else []),timeout=10)
                self.assertEqual(second.returncode,0);self.assertIsNone(process.poll())
                self.assertEqual(records(),2)
            finally:
                (data/'instance.request').write_text('quit')
                try:process.wait(timeout=15)
                except subprocess.TimeoutExpired:process.terminate();process.wait();raise
            self.assertEqual(process.returncode,0)
            report=root/'report.json'
            done=subprocess.run([str(EXE),'--data-dir',str(data),'--sources',str(sources),'--scan','--report',str(report)],timeout=30)
            self.assertEqual(done.returncode,0)
            r=json.loads(report.read_text());self.assertEqual(r['scan']['bytes'],0)
            metrics.update(warm_scan=r['scan'],retained_records=r['recorded'],second_instance_and_restart='passed')
            METRICS.write_text(json.dumps(metrics,indent=2))
            print(json.dumps(metrics,indent=2))

if __name__=='__main__':unittest.main()
