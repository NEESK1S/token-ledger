"""Pure normalization and pricing. No filesystem access or prompt retention."""
from dataclasses import dataclass, asdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from hashlib import sha256
import json
import re
import math
from zoneinfo import ZoneInfo

COUNTS = ('input','cache_read','cache_write','cache_write_long','output','reasoning')


@dataclass
class Event:
    key: str
    provider: str
    ts: float
    session: str
    model: str
    effort: str = 'unknown'
    tier: str = 'unknown'
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    cache_write_long: int = 0
    output: int = 0
    reasoning: int = 0
    flags: str = ''

    @property
    def total(self):
        return self.input+self.cache_read+self.cache_write+self.cache_write_long+self.output


def count(value):
    return max(0, int(value)) if isinstance(value,(int,float)) and not isinstance(value,bool) else 0


def timestamp(value):
    try:
        dt=datetime.fromisoformat(value.replace('Z','+00:00'))
        return dt.timestamp() if dt.tzinfo else None
    except (ValueError,TypeError,AttributeError,OverflowError):
        return None


class Parser:
    VERSION = 3

    def __init__(self, provider, file_id, state=None):
        self.provider=provider
        self.state=dict(state or {})
        self.state['parser_version']=self.VERSION
        self.state.setdefault('session', file_id)
        self.state.setdefault('model','unknown')
        self.state.setdefault('effort','unknown')
        self.state.setdefault('tier','unknown')

    def feed(self, record):
        self.snapshot=None
        self.covered=[]
        self.obsolete=[]
        if not isinstance(record,dict): return None
        if self.provider=='claude': return self._claude(record)
        return self._codex(record)

    def _claude(self,r):
        if r.get('type')!='assistant': return None
        m=r.get('message') or {}
        u=m.get('usage') or {}
        if not isinstance(u,dict) or not u: return None
        model=m.get('model') or 'unknown'
        if model.startswith('<'): return None
        ts=timestamp(r.get('timestamp'))
        if ts is None: return None
        mid=m.get('id') or r.get('uuid')
        if not mid: return None
        key=sha256(('claude:'+str(r.get('requestId',''))+':'+str(mid)).encode()).hexdigest()
        creation=u.get('cache_creation') or {}
        long=count(creation.get('ephemeral_1h_input_tokens'))
        writes=count(u.get('cache_creation_input_tokens'))
        short=count(creation.get('ephemeral_5m_input_tokens'))
        if not creation: short=writes
        else: short=max(short,writes-long)
        tier=u.get('speed') or 'unknown'
        flags=[]
        if writes and not creation:flags.append('cache-duration-assumed')
        if tier=='unknown':flags.append('standard-tier-assumed')
        return Event(key,'claude',ts,str(r.get('sessionId') or self.state['session']),model,
                     str(r.get('perTurnEffort') or r.get('effort') or 'unknown'),tier,count(u.get('input_tokens')),
                     count(u.get('cache_read_input_tokens')),short,long,count(u.get('output_tokens')),
                     count((u.get('output_tokens_details') or {}).get('thinking_tokens')),
                     ','.join(flags))

    def _codex(self,r):
        kind=r.get('type'); p=r.get('payload') or {}
        if not isinstance(p,dict): return None
        if kind=='session_meta':
            if not self.state.get('owner_set'):
                self.state['session']=str(p.get('id') or self.state['session'])
                self.state['owner_set']=True
                source=p.get('source') or {}
                spawn=((source.get('subagent') or {}).get('thread_spawn') or {}) if isinstance(source,dict) else {}
                self.state['parent']=p.get('forked_from_id') or spawn.get('parent_thread_id')
                self.state['fork']=timestamp(r.get('timestamp') or p.get('timestamp'))
            return None
        if kind=='turn_context':
            self.state['model']=p.get('model') or self.state['model']
            self.state['effort']=p.get('effort') or p.get('reasoning_effort') or 'unknown'
            self.state['turn']=p.get('turn_id','')
            if p.get('service_tier'): self.state['tier']=p['service_tier']
            return None
        if kind=='thread_settings_applied' or p.get('type')=='thread_settings_applied':
            settings=p.get('thread_settings') or p.get('settings') or p
            if settings.get('service_tier'): self.state['tier']=settings['service_tier']
            return None
        if kind in ('token_usage_record','compacted'):
            return self._compaction(kind,p,r.get('timestamp'))
        if kind!='event_msg' or p.get('type')!='token_count': return None
        info=p.get('info') or {}
        u=info.get('total_token_usage')
        last=info.get('last_token_usage')
        if not isinstance(u,dict) and not isinstance(last,dict): return None
        current=self._counts(u) if isinstance(u,dict) else None
        prev=self.state.get('counts',[0]*5)
        if current is not None:
            reset=current[0]<prev[0] or current[3]<prev[3]
            delta=current if reset else [max(0,a-b) for a,b in zip(current,prev)]
            self.state['counts']=current
            changed=current!=prev
        else:delta=self._counts(last);changed=True
        ts=timestamp(r.get('timestamp'))
        if ts is None:return None
        key=sha256(json.dumps(['codex',r['timestamp'],current,self.state.get('turn','')],separators=(',',':')).encode()).hexdigest()
        if current is not None:
            fingerprint=sha256(json.dumps([current,self.state.get('turn','')],separators=(',',':')).encode()).hexdigest()
            self.snapshot=dict(key=key,session=self.state['session'],parent=self.state.get('parent'),
                               fork=self.state.get('fork'),ts=ts,fingerprint=fingerprint)
            request=self.state.get('latest_request')
            pending=self.state.get('pending',{}).get(request)
            if changed and pending and (pending['raw']==delta or pending.get('thread')==current):
                self.covered.append(pending['event']['key'])
                self.state.setdefault('done',{})[request]='covered'
                del self.state['pending'][request]
        if not changed:return None
        if isinstance(last,dict):delta=self._counts(last)
        if delta[0]+delta[3]==0:
            self.obsolete.append(key)
            return None
        return self._event(key,ts,delta)

    @staticmethod
    def _counts(u):
        names=(('input_tokens','prompt_tokens','input'),('cached_input_tokens','cache_read_input_tokens','cached_tokens'),
               ('cache_write_input_tokens','cache_creation_input_tokens'),('output_tokens','completion_tokens','output'),
               ('reasoning_output_tokens','reasoning_tokens'))
        return [count(next((u[k] for k in aliases if u.get(k) is not None),0)) for aliases in names]

    def _event(self,key,ts,counts,model=None,inferred=False):
        i,c,w,o,reason=counts
        flags=[]
        if self.state['tier']=='unknown': flags.append('standard-tier-assumed')
        if w: flags.append('cache-duration-assumed')
        if c+w>i: flags.append('inconsistent-input-categories')
        if inferred:flags.append('request-model-inferred')
        c=min(c,i);w=min(w,i-c)
        return Event(key,'codex',ts,self.state['session'],model or self.state['model'],self.state['effort'],
                     self.state['tier'],max(0,i-c-w),c,w,0,o,min(reason,o),','.join(flags))

    def _compaction(self,kind,p,raw_ts):
        request=p.get('response_id' if kind=='token_usage_record' else 'compaction_response_id')
        if not isinstance(request,str) or not request.strip():return None
        pending=self.state.setdefault('pending',{})
        markers=self.state.setdefault('markers',[])
        done=self.state.setdefault('done',{})
        if request in done:return None
        if kind=='token_usage_record':
            u=p.get('usage');ts=timestamp(raw_ts)
            if not isinstance(u,dict) or ts is None:return None
            raw=self._counts(u)
            if not sum(raw[:4]):return None
            key=sha256(('codex-compaction:'+request).encode()).hexdigest()
            event=self._event(key,ts,raw,p.get('model'),not p.get('model'))
            pending[request]=dict(event=asdict(event),raw=raw,
                                  thread=self._counts(p['thread_token_usage']) if isinstance(p.get('thread_token_usage'),dict) else None)
            self.state['latest_request']=request
        elif request not in markers:markers.append(request)
        if request in markers and request in pending:
            done[request]='emitted';markers.remove(request)
            return Event(**pending[request]['event'])
        return None


class PriceBook:
    def __init__(self, data):
        self.data=data
        self.models=data.get('models',{})
        self.version=data.get('verified','custom')
        for model,rate in self.models.items():
            for k in COUNTS[:-1]:
                if k in rate and rate[k] is None:continue
                if k not in rate or not isinstance(rate[k],(int,float)) or not math.isfinite(rate[k]) or rate[k]<0:
                    raise ValueError(f'Invalid {k} rate for {model}')

    def cost(self,e):
        name=re.sub(r'-(?:\d{8}|\d{4}-\d{2}-\d{2})$','',e.model)
        rate=self.models.get(e.model) or self.models.get(name)
        if not rate: return None
        if any(getattr(e,k) and rate[k] is None for k in COUNTS[:-1]):return None
        if e.tier not in ('unknown','standard','default','auto','batch','flex','fast','priority','ultrafast'):
            return None
        multiplier=1
        if e.tier in ('fast','priority','ultrafast','flex','batch'):
            key={'priority':'fast','batch':'flex'}.get(e.tier,e.tier)
            multiplier=rate.get('tiers',{}).get(key)
            if multiplier is None: return None
        prompt=e.input+e.cache_read+e.cache_write+e.cache_write_long
        long=rate.get('long_context',{})
        factors=long if long and prompt>long.get('threshold',float('inf')) else {}
        amount=sum(Decimal(getattr(e,k))*Decimal(str(rate[k] or 0))*Decimal(str(factors.get('output' if k=='output' else 'input',1))) for k in COUNTS[:-1])
        return float(amount*Decimal(str(multiplier))/Decimal(1_000_000))


def period_bounds(period, now=None, tz='America/New_York', year=None, week_start=0, custom=None):
    zone=ZoneInfo(tz)
    now=(now or datetime.now(timezone.utc)).astimezone(zone)
    today=now.replace(hour=0,minute=0,second=0,microsecond=0)
    end=today+timedelta(days=1)
    if period=='Today': start=today
    elif period=='This week': start=today-timedelta(days=(today.weekday()-week_start)%7)
    elif period=='This month': start=today.replace(day=1)
    elif period=='This year': start=today.replace(month=1,day=1)
    elif period=='Year':
        start=datetime(int(year),1,1,tzinfo=zone); end=start.replace(year=start.year+1)
    elif period=='Custom':
        start=datetime.fromisoformat(custom[0]).replace(tzinfo=zone)
        end=datetime.fromisoformat(custom[1]).replace(tzinfo=zone)+timedelta(days=1)
        if end<=start: raise ValueError('End date must be on or after start date')
    elif period in ('All time','Session'): return 0,4102444800
    else: raise ValueError('Unknown period')
    return start.timestamp(),end.timestamp()
