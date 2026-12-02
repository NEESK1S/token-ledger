"""Private numeric snapshots through short-lived rclone processes; no credential storage."""
from datetime import datetime, timezone
import gzip
import hashlib
import json
import math
import os
from pathlib import Path
import re
import subprocess
import threading
import time
import uuid

from .core import COUNTS, Event, Parser, PriceBook
from .storage import FIELDS, Store

LIMIT = 512 * 1024 * 1024
LINE_LIMIT = 65536
IDENTIFIER = re.compile(r'[A-Za-z0-9_.:-]{1,128}\Z')
HASH = re.compile(r'[a-f0-9]{64}\Z')


class Exchange:
    def __init__(self, store, folder, label):
        self.store=store; self.db=store.db; self.folder=Path(folder)
        self.folder.mkdir(parents=True,exist_ok=True)
        self.label=str(label)[:64]
        self.db.executescript('''
          CREATE TABLE IF NOT EXISTS sync_meta (key TEXT PRIMARY KEY,value TEXT);
          CREATE TABLE IF NOT EXISTS sync_peers (device TEXT PRIMARY KEY,revision INTEGER,label TEXT);
          CREATE TABLE IF NOT EXISTS sync_clock (id INTEGER PRIMARY KEY,value INTEGER);
          INSERT OR IGNORE INTO sync_clock VALUES(1,0);
          CREATE TABLE IF NOT EXISTS sync_dirty (
            kind TEXT,key TEXT,session TEXT,revision INTEGER,PRIMARY KEY(kind,key,session));
        ''')
        for table,kind in [('events','event'),('codex_snapshots','snapshot'),('suppressed','suppressed'),('sync_local_events','event')]:
            session='NEW.session' if kind=='snapshot' else "''"
            operations=['INSERT']
            if table=='events':operations+=['UPDATE OF '+','.join(FIELDS)]
            for index,operation in enumerate(operations):
                self.db.executescript(f'''CREATE TRIGGER IF NOT EXISTS sync_change_{table}_{index}
                  AFTER {operation} ON {table} BEGIN
                  UPDATE sync_clock SET value=value+1 WHERE id=1;
                  INSERT OR REPLACE INTO sync_dirty VALUES('{kind}',NEW.key,{session},(SELECT value FROM sync_clock WHERE id=1));
                  END;''')
        with self.db:
            self.db.execute('INSERT OR IGNORE INTO sync_meta VALUES(?,?)',('device',str(uuid.uuid4())))
        self.device=self.db.execute("SELECT value FROM sync_meta WHERE key='device'").fetchone()[0]

    def export(self):
        meta=dict(self.db.execute('SELECT key,value FROM sync_meta'))
        clock=self.db.execute('SELECT value FROM sync_clock WHERE id=1').fetchone()[0]
        last=self.folder/meta.get('file','missing')
        if str(clock)==meta.get('clock') and self.label==meta.get('label') and last.is_file():return last
        today=datetime.now(timezone.utc).date().isoformat()
        checkpoint=meta.get('base_day')!=today or not (self.folder/(self.device+'.base.jsonl.gz')).exists()
        revision=int(meta.get('revision',0))+1
        base_revision=revision if checkpoint else int(meta['base_revision'])
        base_clock=0 if checkpoint else int(meta['base_clock'])
        target=self.folder/(self.device+('.base' if checkpoint else '.delta')+'.jsonl.gz'); temporary=target.with_suffix('.tmp')
        digest=hashlib.sha256(); records=0
        # A read transaction gives a consistent view while the local importer continues in WAL mode.
        try:
            with self.db, temporary.open('wb') as raw, gzip.GzipFile(fileobj=raw,mode='wb',mtime=0,compresslevel=3) as out:
                self.db.execute('BEGIN')
                clock=self.db.execute('SELECT value FROM sync_clock WHERE id=1').fetchone()[0]
                header=dict(kind='header',schema=1,parser=Parser.VERSION,device=self.device,label=self.label,
                            revision=revision,checkpoint=checkpoint,base_revision=base_revision)
                out.write((json.dumps(header,separators=(',',':'))+'\n').encode())
                queries=[('suppressed','SELECT e.key,e.reason FROM suppressed e'),
                         ('snapshot','SELECT e.* FROM codex_snapshots e'),
                         ('event','SELECT '+','.join('e.'+f for f in FIELDS)+' FROM events e JOIN sync_local_events l ON e.key=l.key')]
                for kind,query in queries:
                    if not checkpoint:
                        session=" AND d.session=e.session" if kind=='snapshot' else ''
                        query+=f" WHERE EXISTS (SELECT 1 FROM sync_dirty d WHERE d.kind='{kind}' AND d.key=e.key{session} AND d.revision>{base_clock})"
                    query+=' ORDER BY e.key'+(',e.session' if kind=='snapshot' else '')
                    for row in self.db.execute(query):
                        value=dict(row)
                        for field in ('session','parent'):
                            if value.get(field) is not None and not IDENTIFIER.fullmatch(value[field]):
                                value[field]=hashlib.sha256(value[field].encode()).hexdigest()
                        encoded=(json.dumps(dict(kind=kind,value=value),separators=(',',':'),sort_keys=True)+'\n').encode()
                        out.write(encoded);digest.update(encoded);records+=1
                out.write((json.dumps(dict(kind='end',digest=digest.hexdigest(),records=records))+'\n').encode())
            if digest.hexdigest()==meta.get('digest') and self.label==meta.get('label') and target.name==meta.get('file') and target.exists():
                with self.db:self.db.execute('INSERT OR REPLACE INTO sync_meta VALUES(?,?)',('clock',str(clock)))
                temporary.unlink();return target
            os.replace(temporary,target)
            with self.db:
                updates=[('revision',str(revision)),('digest',digest.hexdigest()),('label',self.label),('clock',str(clock)),('file',target.name)]
                if checkpoint:updates += [('base_day',today),('base_clock',str(clock)),('base_revision',str(revision))]
                self.db.executemany('INSERT OR REPLACE INTO sync_meta VALUES(?,?)',updates)
            return target
        finally:
            if temporary.exists():temporary.unlink()

    def receive(self, path):
        changed=0; total=0; records=0; digest=hashlib.sha256(); ended=False
        with gzip.open(path,'rb') as stream, self.db:
            line=stream.readline(LINE_LIMIT+1)
            if len(line)>LINE_LIMIT:raise ValueError('Oversized sync header')
            header=json.loads(line)
            if (header.get('kind')!='header' or header.get('schema')!=1 or header.get('parser')!=Parser.VERSION
                or not isinstance(header.get('revision'),int) or isinstance(header['revision'],bool) or header['revision']<1):
                raise ValueError('Unsupported sync packet')
            device=str(uuid.UUID(header['device']))
            if device==self.device:return 0
            label=header.get('label','Computer')
            if not isinstance(label,str) or len(label)>64:raise ValueError('Invalid device label')
            previous=self.db.execute('SELECT revision FROM sync_peers WHERE device=?',(device,)).fetchone()
            attributed=self.db.execute('SELECT revision FROM sync_source_revisions WHERE device=?',(device,)).fetchone()
            apply_usage=not previous or header['revision']>previous[0]
            if not apply_usage and attributed and header['revision']<=attributed[0]:return 0
            if type(header.get('checkpoint')) is not bool or type(header.get('base_revision')) is not int:raise ValueError('Invalid checkpoint')
            if not 1<=header['base_revision']<=header['revision']:raise ValueError('Invalid checkpoint revision')
            if not header['checkpoint'] and (not previous or previous[0]<header['base_revision']):raise ValueError('Waiting for earlier checkpoint')
            if not header['checkpoint'] and (not attributed or attributed[0]<header['base_revision']):raise ValueError('Waiting for checkpoint attribution')
            while True:
                line=stream.readline(LINE_LIMIT+1)
                if not line:break
                total+=len(line)
                if len(line)>LINE_LIMIT or total>LIMIT:raise ValueError('Sync packet exceeds size limit')
                item=json.loads(line)
                if ended:raise ValueError('Unexpected trailing sync data')
                if item.get('kind')=='end':
                    if item.get('digest')!=digest.hexdigest() or item.get('records')!=records:raise ValueError('Incomplete sync packet')
                    ended=True;continue
                digest.update(line);records+=1
                kind=item.get('kind');value=item.get('value')
                if not isinstance(value,dict) or not HASH.fullmatch(str(value.get('key',''))):raise ValueError('Invalid sync record')
                if kind=='event':
                    if set(value)!=set(FIELDS) or value['provider'] not in ('codex','claude'):raise ValueError('Invalid event fields')
                    for field in ('model','effort','tier','session'):
                        if not isinstance(value[field],str) or not IDENTIFIER.fullmatch(value[field]):raise ValueError('Invalid metadata')
                    if not isinstance(value['flags'],str) or len(value['flags'])>256 or not re.fullmatch(r'[a-z0-9,-]*',value['flags']):raise ValueError('Invalid flags')
                    for field in COUNTS:
                        if type(value[field]) is not int or not 0<=value[field]<=2**53:raise ValueError('Invalid token count')
                    if not isinstance(value['ts'],(int,float)) or not math.isfinite(value['ts']) or not 0<=value['ts']<4102444800:raise ValueError('Invalid timestamp')
                    self.db.execute('INSERT OR IGNORE INTO sync_sources VALUES(?,?)',(device,value['key']))
                    # Logs observed on this computer remain authoritative over remote copies.
                    if apply_usage and (value['provider']=='claude' or not self.db.execute('SELECT 1 FROM sync_local_events WHERE key=?',(value['key'],)).fetchone()):
                        changed+=self.store._put(Event(**value),local=False)
                elif kind=='suppressed':
                    if set(value)!={'key','reason'} or value['reason'] not in ('fork-replay','counter-covered','detail-only-counter-change'):raise ValueError('Invalid correction')
                    if apply_usage:changed+=self.store._suppress(value['key'],value['reason'])
                elif kind=='snapshot':
                    if set(value)!={'key','session','fingerprint','ts','parent','fork'} or not HASH.fullmatch(str(value['fingerprint'])):raise ValueError('Invalid snapshot')
                    for field in ('session','parent'):
                        if value[field] is not None and (not isinstance(value[field],str) or not IDENTIFIER.fullmatch(value[field])):raise ValueError('Invalid session')
                    for field in ('ts','fork'):
                        if value[field] is not None and (not isinstance(value[field],(int,float)) or not math.isfinite(value[field]) or not 0<=value[field]<4102444800):raise ValueError('Invalid snapshot time')
                    if apply_usage:changed+=self.store._snapshot(value)
                else:raise ValueError('Unknown sync record')
            if not ended:raise ValueError('Truncated sync packet')
            if apply_usage:self.db.execute('INSERT OR REPLACE INTO sync_peers VALUES(?,?,?)',(device,header['revision'],label))
            self.db.execute('INSERT OR REPLACE INTO sync_source_revisions VALUES(?,?)',(device,header['revision']))
        return changed


def validate_config(config):
    result=dict(config)
    remote=str(result.get('remote','')).strip().rstrip('/')
    if not re.fullmatch(r'[A-Za-z0-9_-]{2,64}:[A-Za-z0-9 _./-]+',remote):raise ValueError('Use a remote and dedicated folder, such as drive:TokenLedgerSync/v1')
    if any(part in ('','..','.') for part in remote.split(':',1)[1].split('/')):raise ValueError('Choose a dedicated sync folder')
    exe=Path(result.get('executable',''))
    if not exe.is_file():raise ValueError('Select the installed rclone.exe')
    conf=str(result.get('config_file','')).strip()
    if conf and not Path(conf).is_file():raise ValueError('Rclone config file was not found')
    interval=int(result.get('interval',300))
    if not 60<=interval<=3600:raise ValueError('Sync interval must be between 60 and 3600 seconds')
    label=str(result.get('label','Computer')).strip()
    if not label or len(label)>64 or any(ord(c)<32 for c in label):raise ValueError('Use a device label of 1–64 characters')
    result.update(remote=remote,executable=str(exe),config_file=conf,interval=interval,label=label)
    return result


class SyncWorker:
    def __init__(self,data,config,notify):
        self.data=Path(data);self.config=validate_config(config);self.notify=notify
        self.cancel=threading.Event();self.wake=threading.Event();self.thread=None;self.process=None
        self.retry_delay=self.config['interval']

    def command(self,*args):
        command=[self.config['executable']]
        if self.config['config_file']:command+=['--config',self.config['config_file']]
        return command+list(args)+['--ask-password=false','--retries','1','--low-level-retries','1',
                                  '--contimeout','10s','--timeout','30s','--transfers','1','--checkers','1']

    def transfer(self,*args):
        if self.cancel.is_set():raise OSError('Sync stopped')
        self.process=subprocess.Popen(self.command(*args),stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
        deadline=time.monotonic()+90
        try:
            while self.process.poll() is None:
                if self.cancel.wait(.2) or time.monotonic()>deadline:
                    self.process.kill();self.process.wait();raise OSError('Sync stopped or timed out')
            if self.process.returncode:raise OSError(f'rclone exit {self.process.returncode}')
        finally:self.process=None

    def cycle(self):
        store=None;status={};status_path=self.data/'sync-status.json'
        try:
            if status_path.exists():status=json.loads(status_path.read_text(encoding='utf-8'))
            book=PriceBook(json.loads((self.data/'pricing.json').read_text(encoding='utf-8')))
            store=Store(self.data/'ledger.sqlite',book)
            folder=self.data/'sync';outbox=folder/'outbox';inbox=folder/'inbox';inbox.mkdir(parents=True,exist_ok=True)
            exchange=Exchange(store,outbox,self.config['label']);changed=0
            # Read cached packets before network work, including one-time attribution
            # of history imported by older versions. The second pass skips revisions
            # already processed, while accepting files updated by this transfer.
            for download in (False,True):
                if download:
                    exchange.export()
                    self.transfer('copy',str(outbox.resolve()),self.config['remote'],'--include','/*.jsonl.gz','--max-depth','1')
                    self.transfer('copy',self.config['remote'],str(inbox.resolve()),'--exclude','/'+exchange.device+'.*',
                                  '--include','/*.jsonl.gz','--max-depth','1')
                rejected=0
                for path in sorted(inbox.glob('*.jsonl.gz')):
                    if self.cancel.is_set():raise OSError('Sync stopped')
                    if not re.fullmatch(r'[a-f0-9-]{36}\.(base|delta)\.jsonl\.gz',path.name):continue
                    try:changed+=exchange.receive(path)
                    except (ValueError,KeyError,TypeError,EOFError,OSError):rejected+=1
            if rejected:raise ValueError(f'{rejected} incomplete or incompatible usage files')
            self.retry_delay=self.config['interval']
            status.update(ok=True,last_success=datetime.now(timezone.utc).isoformat(),error='',
                          peers=store.db.execute('SELECT count(*) FROM sync_peers').fetchone()[0],changed=changed)
        except Exception as error:
            self.retry_delay=min(max(self.config['interval'],self.retry_delay)*2,1800)
            status.update(ok=False,error=f'{type(error).__name__}: '+(str(error) if isinstance(error,(OSError,ValueError)) else 'Sync could not finish'))
        finally:
            if store:store.close()
        temporary=status_path.with_suffix('.tmp')
        temporary.write_text(json.dumps(status,indent=2),encoding='utf-8');os.replace(temporary,status_path)
        self.notify(dict(kind='sync',**status))
        return status['ok']

    def start(self):
        self.thread=threading.Thread(target=self._run,name='ledger-sync',daemon=True);self.thread.start()

    def _run(self):
        while not self.cancel.is_set():
            self.cycle()
            self.wake.wait(self.retry_delay);self.wake.clear()

    def stop(self):
        self.cancel.set();self.wake.set()
        if self.thread and self.thread is not threading.current_thread():self.thread.join(4)
