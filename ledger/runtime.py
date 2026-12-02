"""Portable launcher and an offline, headless import/report mode."""
import argparse
import json
import os
from pathlib import Path
import shutil
import sys
import time
import traceback
from .core import PriceBook
from .storage import Store


class Instance:
    """OS-released lock plus a local file mailbox; no listening network port."""
    def __init__(self,data):
        self.data=Path(data);self.data.mkdir(parents=True,exist_ok=True)
        self.handle=None;self.owned=False

    def acquire(self):
        import msvcrt
        self.handle=open(self.data/'instance.lock','a+b')
        if self.handle.tell()==0:self.handle.write(b'0');self.handle.flush()
        self.handle.seek(0)
        try:msvcrt.locking(self.handle.fileno(),msvcrt.LK_NBLCK,1)
        except OSError:self.handle.close();self.handle=None;return False
        self.owned=True
        self.consume()  # discard a stale request from a previous run
        return True

    def signal(self,command):
        (self.data/'instance.request').write_text(command,encoding='utf-8')

    def consume(self):
        path=self.data/'instance.request'
        try:
            value=path.read_text(encoding='utf-8');path.unlink();return value
        except OSError:return None

    def close(self):
        if self.handle:self.handle.close();self.handle=None
        self.owned=False


def scan(data,roots=None):
    from .ui import default_roots
    data=Path(data);data.mkdir(parents=True,exist_ok=True)
    config=json.loads((data/'settings.json').read_text(encoding='utf-8')) if (data/'settings.json').exists() else {}
    if roots is None:roots=config.get('roots',default_roots())
    price=data/'pricing.json'
    if not price.exists():shutil.copyfile(Path(__file__).with_name('pricing.json'),price)
    store=Store(data/'ledger.sqlite',PriceBook(json.loads(price.read_text(encoding='utf-8'))),config.get('timezone','America/New_York'))
    started=time.perf_counter();metrics=dict(bytes=0,events=0,errors=0,files=0,unsupported=0)
    try:
        for provider,folder in roots:
            for path in Path(folder).rglob('*'):
                if not path.name.lower().endswith(('.jsonl','.jsonl.zst')):continue
                result=store.ingest(path,provider);metrics['files']+=1
                for key in result:metrics[key]+=result[key]
        report=store.report(0,4102444800)
        metrics['seconds']=round(time.perf_counter()-started,4);report['scan']=metrics
        return report
    finally:store.close()


def run_ui(app,sleeper=time.sleep):
    """Bound native event processing to avoid a Windows/Tk idle spin with large lists."""
    while not app.closed:
        app.root.update()
        if not app.closed:sleeper(.25 if app.root.state()=='withdrawn' else .08)


def main(argv=None):
    parser=argparse.ArgumentParser(description='Local Codex + Claude Code token ledger')
    base=Path(sys.executable).parent if getattr(sys,'frozen',False) else Path(__file__).resolve().parent.parent
    parser.add_argument('--data-dir',type=Path,default=base/'data')
    parser.add_argument('--sources',type=Path,help='JSON file containing [provider, folder] pairs')
    parser.add_argument('--scan',action='store_true',help='Import available logs and exit')
    parser.add_argument('--report',type=Path,help='Write a JSON report with --scan')
    parser.add_argument('--no-tray',action='store_true')
    parser.add_argument('--background',action='store_true',help='Start hidden in the notification area')
    startup=parser.add_mutually_exclusive_group()
    startup.add_argument('--enable-startup',action='store_true',help='Start this portable copy at Windows sign-in')
    startup.add_argument('--disable-startup',action='store_true',help='Remove Token Ledger from Windows sign-in startup')
    parser.add_argument('--quit',action='store_true',help='Ask the running instance to quit')
    args=parser.parse_args(argv)
    if args.enable_startup or args.disable_startup:
        if not getattr(sys,'frozen',False):parser.error('Configure startup using the packaged TokenLedger.exe')
        from .startup import Startup
        Startup(sys.executable,args.data_dir).configure(args.enable_startup)
        return 0
    instance=Instance(args.data_dir)
    if args.quit:instance.signal('quit');return 0
    if not instance.acquire():
        if not args.scan and not args.background:instance.signal('show')
        return 2 if args.scan else 0
    try:
        roots=json.loads(args.sources.read_text(encoding='utf-8')) if args.sources else None
        if args.scan:
            report=scan(args.data_dir,roots)
            if args.report:args.report.write_text(json.dumps(report,indent=2),encoding='utf-8')
            elif sys.stdout:print(json.dumps(report,indent=2))
            return 0
        import tkinter as tk
        from .ui import App
        root=tk.Tk()
        if args.background:root.withdraw()
        app=App(root,args.data_dir,roots=roots,tray=not args.no_tray)
        if args.background and not app.tray:root.iconify()
        def mailbox():
            if app.closed:return
            command=instance.consume()
            if command=='quit':app.quit();return
            if command=='show':app.show()
            root.after(1500,mailbox)
        root.after(1500,mailbox)
        run_ui(app)
        return 0
    except Exception:
        error=traceback.format_exc()
        (args.data_dir/'startup-error.txt').write_text(error,encoding='utf-8')
        if sys.stderr:sys.stderr.write(error)
        if not args.scan:
            from tkinter import messagebox
            messagebox.showerror('Token Ledger could not start',f'See startup-error.txt in:\n{args.data_dir}')
        return 1
    finally:instance.close()
