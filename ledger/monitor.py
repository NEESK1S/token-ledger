"""OS file notifications, coalesced appends and infrequent reconciliation."""
from pathlib import Path
import threading
import time
from zstandard import ZstdError
from watchdog.events import FileSystemEventHandler
from watchdog.observers import Observer
from .storage import Store


class Monitor:
    def __init__(self,db,book,roots,notify,debounce=1.0,reconcile=300,tz='America/New_York'):
        self.db=db;self.book=book;self.roots=[(p,Path(r)) for p,r in roots]
        self.notify=notify;self.debounce=debounce;self.reconcile=reconcile;self.tz=tz
        self.cancel=threading.Event();self.wake=threading.Event();self.lock=threading.Lock()
        self.pending=set();self.scan_requested=False
        self.metrics=dict(bytes=0,events=0,scans=0,files=0,errors=0,unsupported=0)
        self.observer=None;self.worker=None

    def start(self):
        self.worker=threading.Thread(target=self._run,name='ledger-import',daemon=True)
        self.worker.start()

    def request_scan(self):
        self.scan_requested=True;self.wake.set()

    def stop(self):
        self.cancel.set();self.wake.set()
        if self.worker and self.worker is not threading.current_thread(): self.worker.join(15)

    def _changed(self,path,provider):
        if not str(path).lower().endswith(('.jsonl','.jsonl.zst')):return
        with self.lock:self.pending.add((provider,path))
        self.wake.set()

    def _watch(self):
        if self.observer:
            self.observer.stop();self.observer.join(3)
        self.observer=Observer()
        outer=self
        class Handler(FileSystemEventHandler):
            def __init__(self,provider):self.provider=provider
            def on_modified(self,event):
                if not event.is_directory:outer._changed(event.src_path,self.provider)
            def on_created(self,event):
                if not event.is_directory:outer._changed(event.src_path,self.provider)
            def on_moved(self,event):
                if not event.is_directory:outer._changed(event.dest_path,self.provider)
        for provider,root in self.roots:
            if root.is_dir():self.observer.schedule(Handler(provider),str(root),recursive=True)
        self.observer.start()

    def _ingest(self,store,provider,path):
        try:
            result=store.ingest(path,provider)
            for k in ('bytes','events','errors'):self.metrics[k]+=result[k]
            return result['events']>0
        except (OSError,ValueError,ZstdError) as error:
            self.metrics['errors']+=1
            self.notify({'kind':'warning','text':f'Could not read a {provider} log ({type(error).__name__}). Other files continue.'})
            return False

    def _scan(self,store):
        files=[];unsupported=0
        for provider,root in self.roots:
            if root.is_dir():
                for path in root.rglob('*'):
                    if path.name.lower().endswith(('.jsonl','.jsonl.zst')):files.append((provider,str(path)))
        self.metrics['files']=len(files);self.metrics['unsupported']=unsupported
        changed=False
        for index,(provider,path) in enumerate(files):
            if self.cancel.is_set():return
            changed=self._ingest(store,provider,path) or changed
            if index%25==0:self.notify({'kind':'progress','text':f'Importing local history · {index+1}/{len(files)} files'})
        self.metrics['scans']+=1
        self.notify({'kind':'ready','changed':changed,'metrics':dict(self.metrics)})

    def _run(self):
        store=None
        try:
            store=Store(self.db,self.book,self.tz)
            self._watch();self._scan(store)
            next_scan=time.monotonic()+self.reconcile
            while not self.cancel.is_set():
                self.wake.wait(max(.1,next_scan-time.monotonic()));self.wake.clear()
                if self.cancel.is_set():break
                if self.scan_requested or time.monotonic()>=next_scan:
                    self.scan_requested=False;self._watch();self._scan(store)
                    next_scan=time.monotonic()+self.reconcile
                else:
                    if self.cancel.wait(self.debounce):break
                    with self.lock:pending=self.pending;self.pending=set()
                    changed=False
                    for provider,path in pending:
                        if self.cancel.is_set():break
                        changed=self._ingest(store,provider,path) or changed
                    if changed:self.notify({'kind':'updated','metrics':dict(self.metrics)})
        except Exception as error:
            self.notify({'kind':'error','text':f'Tracking stopped: {type(error).__name__}: {error}'})
        finally:
            if self.observer:self.observer.stop();self.observer.join(3)
            if store:store.close()
