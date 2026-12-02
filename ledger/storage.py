"""Incremental, transactional SQLite ledger. Retains numbers, never message content."""
import csv
import hashlib
import json
import io
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime
from pathlib import Path
import sqlite3
from zoneinfo import ZoneInfo
from .core import COUNTS, Event, Parser

FIELDS=tuple(Event.__dataclass_fields__)
MAX_LINE=16*1024*1024


class Store:
    def __init__(self,path,book,tz='America/New_York'):
        self.path=Path(path); self.path.parent.mkdir(parents=True,exist_ok=True)
        self.book=book; self.tz=tz
        self.db=sqlite3.connect(str(self.path),timeout=20)
        self.db.row_factory=sqlite3.Row
        self.db.execute('PRAGMA journal_mode=WAL')
        self.db.execute('PRAGMA synchronous=NORMAL')
        self.db.execute('PRAGMA cache_size=-4096')
        self.db.execute('PRAGMA busy_timeout=20000')
        version=self.db.execute('PRAGMA user_version').fetchone()[0]
        had_sync=self.db.execute("SELECT 1 FROM sqlite_master WHERE name='sync_local_events'").fetchone()
        if version not in (0,1,2):
            self.db.close(); raise ValueError('This ledger was created by a newer app version')
        if version==1:
            backups=self.path.parent/'backups';backups.mkdir(exist_ok=True)
            backup=backups/'before-accounting-v2.sqlite'
            if not backup.exists():self.backup(backup)
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS events (
          key TEXT PRIMARY KEY, provider TEXT NOT NULL, ts REAL NOT NULL,
          session TEXT, model TEXT, effort TEXT, tier TEXT,
          input INTEGER, cache_read INTEGER, cache_write INTEGER, cache_write_long INTEGER,
          output INTEGER, reasoning INTEGER, flags TEXT,
          cost_nano INTEGER, price_version TEXT, day TEXT);
        CREATE INDEX IF NOT EXISTS event_time ON events(ts);
        CREATE INDEX IF NOT EXISTS event_session ON events(session);
        CREATE TABLE IF NOT EXISTS files (
          path TEXT PRIMARY KEY, provider TEXT, size INTEGER, mtime INTEGER,
          offset INTEGER, signature TEXT, state TEXT, errors INTEGER DEFAULT 0);
        CREATE TABLE IF NOT EXISTS codex_snapshots (
          key TEXT,session TEXT,fingerprint TEXT,ts REAL,parent TEXT,fork REAL,
          PRIMARY KEY(key,session));
        CREATE INDEX IF NOT EXISTS snapshot_match ON codex_snapshots(session,fingerprint);
        CREATE INDEX IF NOT EXISTS snapshot_parent ON codex_snapshots(parent,fingerprint);
        CREATE TABLE IF NOT EXISTS suppressed (key TEXT PRIMARY KEY,reason TEXT);
        CREATE TABLE IF NOT EXISTS sync_local_events (key TEXT PRIMARY KEY);
        CREATE TABLE IF NOT EXISTS sync_sources (device TEXT,key TEXT,PRIMARY KEY(device,key));
        CREATE TABLE IF NOT EXISTS sync_source_revisions (device TEXT PRIMARY KEY,revision INTEGER);
        CREATE TABLE IF NOT EXISTS sync_peers (device TEXT PRIMARY KEY,revision INTEGER,label TEXT);
        PRAGMA user_version=2;
        ''')
        if not had_sync:
            with self.db:self.db.execute('INSERT OR IGNORE INTO sync_local_events SELECT key FROM events')
        if version==1:
            with self.db:
                self.db.execute("UPDATE events SET flags=flags || ',legacy-unrevalidated' WHERE provider='codex'")

    def close(self): self.db.close()

    def _put(self,event,local=True):
        if local:self.db.execute('INSERT OR IGNORE INTO sync_local_events VALUES(?)',(event.key,))
        if self.db.execute('SELECT 1 FROM suppressed WHERE key=?',(event.key,)).fetchone():return False
        if event.provider=='codex' and self.db.execute('''SELECT 1 FROM codex_snapshots child
          WHERE child.key=? AND child.session=? AND child.parent IS NOT NULL AND
          (child.ts<child.fork OR EXISTS (SELECT 1 FROM codex_snapshots parent
           WHERE parent.session=child.parent AND parent.fingerprint=child.fingerprint
           AND parent.ts<=child.fork AND parent.key=child.key))''',(event.key,event.session)).fetchone():return False
        old=self.db.execute('SELECT * FROM events WHERE key=?',(event.key,)).fetchone()
        if old:
            if all(getattr(event,k)==old[k] for k in FIELDS):return False
            if event.provider=='claude':
                for k in COUNTS: setattr(event,k,max(getattr(event,k),old[k]))
                # Stream chunks may omit metadata already recorded for this response.
                for field in ('model','effort','tier'):
                    if getattr(event,field)=='unknown' and old[field]!='unknown':
                        setattr(event,field,old[field])
                if event.tier!='unknown':
                    event.flags=','.join(f for f in event.flags.split(',') if f!='standard-tier-assumed')
                event.ts=min(event.ts,old['ts'])
                event.session=old['session']
            elif 'legacy-unrevalidated' in event.flags and 'legacy-unrevalidated' not in old['flags']:
                return False
        price=self.book.cost(event)
        data=asdict(event)
        data.update(cost_nano=None if price is None else round(price*1e9),price_version=self.book.version,
                    day=datetime.fromtimestamp(event.ts,ZoneInfo(self.tz)).date().isoformat())
        names=','.join(data)
        self.db.execute(f'INSERT OR REPLACE INTO events ({names}) VALUES ({",".join("?" for _ in data)})',tuple(data.values()))
        return True

    def _suppress(self,key,reason):
        self.db.execute('INSERT OR REPLACE INTO suppressed VALUES(?,?)',(key,reason))
        return self.db.execute('DELETE FROM events WHERE key=?',(key,)).rowcount

    def _snapshot(self,s):
        self.db.execute('INSERT OR REPLACE INTO codex_snapshots VALUES(?,?,?,?,?,?)',
                        tuple(s[k] for k in ('key','session','fingerprint','ts','parent','fork')))
        removed=0
        if s['parent'] and s['fork']:
            parent=self.db.execute('SELECT key FROM codex_snapshots WHERE session=? AND fingerprint=? AND ts<=? LIMIT 1',
                                   (s['parent'],s['fingerprint'],s['fork'])).fetchone()
            if parent and parent['key']!=s['key']:removed+=self._suppress(s['key'],'fork-replay')
        for child in self.db.execute('SELECT key FROM codex_snapshots WHERE parent=? AND fingerprint=? AND fork>=?',
                                      (s['session'],s['fingerprint'],s['ts'])).fetchall():
            if child['key']!=s['key']:removed+=self._suppress(child['key'],'fork-replay')
        return removed

    def ingest(self,path,provider):
        path=Path(path); result={'bytes':0,'events':0,'errors':0}
        try: stat=path.stat()
        except (FileNotFoundError,PermissionError): return result
        name=str(path.resolve())
        old=self.db.execute('SELECT * FROM files WHERE path=?',(name,)).fetchone()
        old_state=json.loads(old['state']) if old else {}
        current_parser=old_state.get('parser_version')==Parser.VERSION
        if old and current_parser and stat.st_size==old['size'] and stat.st_mtime_ns==old['mtime']: return result
        compressed=path.name.endswith('.jsonl.zst')
        with ExitStack() as stack:
            raw=stack.enter_context(path.open('rb'))
            signature=hashlib.sha256(raw.read(min(128,old['offset'] if old and old['offset'] and not compressed else stat.st_size))).hexdigest()
            valid=not compressed and old and current_parser and stat.st_size>old['size'] and signature==old['signature']
            offset=old['offset'] if valid else 0
            parser=Parser(provider,path.stem,json.loads(old['state']) if valid else None)
            raw.seek(offset)
            if compressed:
                import zstandard
                stream=stack.enter_context(io.BufferedReader(zstandard.ZstdDecompressor().stream_reader(raw,read_across_frames=True)))
            else:stream=raw
            with self.db:
                while True:
                    line=stream.readline(MAX_LINE+1)
                    if not line: break
                    consumed=len(line)
                    if len(line)>MAX_LINE:
                        # Bounded memory even for giant tool-result lines. Count the omission.
                        while line and not line.endswith(b'\n'):
                            line=stream.readline(MAX_LINE+1);consumed+=len(line)
                        if not line.endswith(b'\n'):break
                        result['errors']+=1;offset+=consumed;continue
                    if not line.endswith(b'\n'):
                        break
                    offset+=consumed
                    try:
                        event=parser.feed(json.loads(line))
                        for key in parser.covered:result['events']+=self._suppress(key,'counter-covered')
                        for key in parser.obsolete:result['events']+=self._suppress(key,'detail-only-counter-change')
                        if parser.snapshot:result['events']+=self._snapshot(parser.snapshot)
                        if event and self._put(event): result['events']+=1
                    except (ValueError,TypeError,AttributeError,OverflowError,KeyError):
                        result['errors']+=1
                result['bytes']=offset-(old['offset'] if valid else 0)
                if not compressed:
                    raw.seek(0)
                    signature=hashlib.sha256(raw.read(min(128,offset))).hexdigest()
                # Use captured stat: writes during the read trigger another incremental pass.
                self.db.execute('INSERT OR REPLACE INTO files VALUES(?,?,?,?,?,?,?,?)',
                    (name,provider,stat.st_size,stat.st_mtime_ns,offset,signature,
                     json.dumps(parser.state),result['errors']+(old['errors'] if old else 0)))
        return result

    def _where(self,start,end,provider=None,model=None,effort=None,session=None,device=None):
        clauses=['ts>=?','ts<?']; args=[start,end]
        for field,value in [('provider',provider),('model',model),('effort',effort),('session',session)]:
            if value and value!='All': clauses.append(field+'=?');args.append(value)
        if device=='local':clauses.append('key IN (SELECT key FROM sync_local_events)')
        elif device:
            clauses.append('key IN (SELECT key FROM sync_sources WHERE device=?)');args.append(device)
        return ' AND '.join(clauses),args

    def report(self,start,end,provider=None,model=None,effort=None,session=None,device=None):
        where,args=self._where(start,end,provider,model,effort,session,device)
        sums=','.join(f'SUM({k}) AS {k}' for k in COUNTS)
        groups=self.db.execute(f'''SELECT provider,model,effort,tier,day,{sums},
          SUM(COALESCE(cost_nano,0)) AS cost_nano,COUNT(*) AS requests,
          SUM(cost_nano IS NULL) AS unpriced,SUM(flags!='') AS assumed
          FROM events WHERE {where} GROUP BY provider,model,effort,tier,day''',args).fetchall()
        def blank():return dict(tokens=0,usd=0.,requests=0,unpriced=0,assumed=0,**{k:0 for k in COUNTS})
        total=blank();providers={'codex':blank(),'claude':blank()};breakdown={};days={}
        for row in groups:
            r=dict(row);r['tokens']=sum(r[k] for k in COUNTS[:-1]);r['usd']=r['cost_nano']/1e9
            key=(r['provider'],r['model'],r['effort'],r['tier'])
            if key not in breakdown:breakdown[key]=dict(provider=key[0],model=key[1],effort=key[2],tier=key[3],**blank())
            days.setdefault(r['day'],{'codex':0,'claude':0,'usd':0})
            days[r['day']][r['provider']]+=r['tokens'];days[r['day']]['usd']+=r['usd']
            for target in (total,providers[r['provider']],breakdown[key]):
                for k in total: target[k]+=r[k]
        coverage_where,coverage_args=self._where(0,4102444800,device=device)
        coverage=self.db.execute('SELECT MIN(ts),MAX(ts),COUNT(*) FROM events WHERE '+coverage_where,coverage_args).fetchone()
        errors=self.db.execute('SELECT COALESCE(SUM(errors),0) FROM files').fetchone()[0]
        return {'total':total,'providers':providers,'breakdown':sorted(breakdown.values(),key=lambda r:r['tokens'],reverse=True),
                'days':dict(sorted(days.items())),'since':coverage[0],'latest':coverage[1],'recorded':coverage[2],'errors':errors}

    def devices(self):
        tables={r[0] for r in self.db.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        label=None
        if 'sync_meta' in tables:label=self.db.execute("SELECT value FROM sync_meta WHERE key='label'").fetchone()
        result=[{'id':'local','label':label[0] if label else 'This computer'}]
        if 'sync_peers' in tables:
            result += [dict(id=r[0],label=r[1]) for r in self.db.execute('SELECT device,label FROM sync_peers ORDER BY label,device')]
        return result

    def choices(self):
        return {'models':[r[0] for r in self.db.execute('SELECT DISTINCT model FROM events ORDER BY model')],
                'efforts':[r[0] for r in self.db.execute('SELECT DISTINCT effort FROM events ORDER BY effort')],
                'sessions':[dict(r) for r in self.db.execute('SELECT session,provider,MAX(ts) AS last FROM events GROUP BY session,provider ORDER BY last DESC LIMIT 500')]}

    def backup(self,path):
        if Path(path).resolve()==self.path.resolve(): raise ValueError('Choose a different backup filename')
        target=sqlite3.connect(str(path))
        try:self.db.backup(target)
        finally:target.close()

    def restore(self,path):
        if Path(path).resolve()==self.path.resolve(): raise ValueError('Choose a backup, not the active ledger')
        source=sqlite3.connect(Path(path).resolve().as_uri()+'?mode=ro',uri=True)
        source.row_factory=sqlite3.Row
        try:
            version=source.execute('PRAGMA user_version').fetchone()[0]
            if version not in (1,2) or source.execute('PRAGMA quick_check').fetchone()[0]!='ok':
                raise ValueError('This is not a valid Token Ledger backup')
            tables={r[0] for r in source.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            local_keys={r[0] for r in source.execute('SELECT key FROM sync_local_events')} if 'sync_local_events' in tables else None
            with self.db:
                if version==2:
                    for row in source.execute('SELECT * FROM suppressed'):self._suppress(row['key'],row['reason'])
                    for row in source.execute('SELECT * FROM codex_snapshots'):self._snapshot(dict(row))
                for row in source.execute('SELECT '+','.join(FIELDS)+' FROM events'):
                    event=Event(**dict(row))
                    if version==1 and event.provider=='codex':event.flags+=',legacy-unrevalidated'
                    self._put(event,local=local_keys is None or event.key in local_keys)
                if 'sync_sources' in tables:
                    self.db.executemany('INSERT OR IGNORE INTO sync_sources VALUES(?,?)',source.execute('SELECT device,key FROM sync_sources'))
                if 'sync_peers' in tables:
                    self.db.executemany('INSERT OR IGNORE INTO sync_peers VALUES(?,0,?)',source.execute('SELECT device,label FROM sync_peers'))
        finally: source.close()

    def export(self,path,start,end,**filters):
        where,args=self._where(start,end,**filters)
        columns=['provider','ts','session','model','effort','tier',*COUNTS,'cost_nano','price_version','flags']
        with open(path,'w',encoding='utf-8-sig',newline='') as out:
            writer=csv.writer(out);writer.writerow(columns)
            for r in self.db.execute('SELECT '+','.join(columns)+f' FROM events WHERE {where} ORDER BY ts',args):
                # Spreadsheet-safe text, without changing numeric fields.
                writer.writerow("'"+v if isinstance(v,str) and v.startswith(('=','+','-','@')) else v for v in r)

    def reprice(self,book):
        with self.db:
            for row in self.db.execute('SELECT '+','.join(FIELDS)+' FROM events').fetchall():
                e=Event(**dict(row));price=book.cost(e)
                self.db.execute('UPDATE events SET cost_nano=?,price_version=? WHERE key=?',
                                (None if price is None else round(price*1e9),book.version,e.key))
        self.book=book
