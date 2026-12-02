"""Native desktop interface. No webview, server, or continuous animation."""
import json
import os
from pathlib import Path
import queue
import shutil
import sys
import threading
from datetime import datetime, timezone
from zoneinfo import ZoneInfo
import tkinter as tk
from tkinter import ttk, filedialog, messagebox
from .core import PriceBook, period_bounds
from .storage import Store
from .monitor import Monitor
from .sync import SyncWorker, validate_config

BG='#ffffff'; SURFACE='#f5f5f5'; INK='#252525'; MUTED='#616161'; LINE='#e6e6e6'
AMBER='#966013'; TEAL='#27766d'; RUST='#a05c3c'
PERIODS=('Today','This week','This month','This year','Year','All time','Session','Custom')


def compact_number(value):
    for divisor,suffix in ((1e9,'B'),(1e6,'M'),(1e3,'K')):
        if value>=divisor:return f'{value/divisor:,.2f}{suffix}'
    return f'{value:,.0f}'


def money(value):
    return f'${value:,.4f}' if 0<value<.01 else f'${value:,.2f}'


def default_roots():
    home=Path.home()
    codex=Path(os.environ.get('CODEX_HOME',home/'.codex'))
    claude=Path(os.environ.get('CLAUDE_CONFIG_DIR',home/'.claude'))
    result=[('codex',str(codex/'sessions')),('codex',str(codex/'archived_sessions')),('claude',str(claude/'projects'))]
    appdata=Path(os.environ.get('APPDATA',home/'AppData'/'Roaming'))/'Claude'
    for name in ('claude-code-sessions','local-agent-mode-sessions'):
        if (appdata/name).is_dir():result.append(('claude',str(appdata/name)))
    return result


class App:
    def __init__(self,root,data_dir,roots=None,auto_start=True,tray=True):
        self.root=root;self.data=Path(data_dir);self.data.mkdir(parents=True,exist_ok=True)
        self.config={'timezone':'America/New_York','week_start':0,'pinned':False,'delay':1,'roots':roots if roots is not None else default_roots()}
        self.config_error=''
        settings=self.data/'settings.json'
        if settings.exists():
            try:
                loaded=json.loads(settings.read_text(encoding='utf-8'))
                ZoneInfo(loaded.get('timezone','America/New_York'))
                self.config.update(loaded)
            except (ValueError,KeyError,OSError) as exc:self.config_error='Settings could not be read; using defaults.'
        if roots is not None:self.config['roots']=roots
        price_file=self.data/'pricing.json'
        if not price_file.exists():shutil.copyfile(Path(__file__).with_name('pricing.json'),price_file)
        self.book=PriceBook(json.loads(price_file.read_text(encoding='utf-8')))
        self.store=Store(self.data/'ledger.sqlite',self.book,self.config['timezone'])
        self.queue=queue.Queue();self.monitor=None;self.syncer=None;self.tray=None;self.closed=False;self.expanded=False
        self.last_day='';self.last_update='';self.report={};self.session_map={}
        self.root.title('Token Ledger');self.root.geometry(self.config.get('geometry','500x700'))
        self.root.minsize(480,700);self.root.configure(bg=BG)
        self.root.option_add('*Font',('Segoe UI',10))
        self.root.protocol('WM_DELETE_WINDOW',self.hide)
        style=ttk.Style(root);style.theme_use('clam')
        style.configure('.',font=('Segoe UI',10),background=BG,foreground=INK)
        style.configure('TFrame',background=BG);style.configure('TLabel',background=BG,foreground=INK)
        style.configure('Muted.TLabel',foreground=MUTED)
        style.configure('TButton',padding=(10,6),background=SURFACE,borderwidth=1,relief='flat')
        style.map('TButton',background=[('active','#eaeaea'),('pressed','#dedede')])
        style.configure('TCombobox',padding=5,fieldbackground=BG,background=SURFACE,arrowsize=13)
        style.map('TCombobox',fieldbackground=[('readonly',BG)],foreground=[('readonly',INK)])
        style.configure('Treeview',rowheight=29,fieldbackground=BG,background=BG,borderwidth=0)
        style.configure('Treeview.Heading',font=('Segoe UI',9,'bold'),background=SURFACE,padding=6)
        style.map('Treeview',background=[('selected','#f3e5cb')],foreground=[('selected',INK)])
        self.period=tk.StringVar(root,'Today');self.year=tk.StringVar(root,str(datetime.now(ZoneInfo(self.config['timezone'])).year))
        self.pinned=tk.BooleanVar(root,self.config['pinned']);self.model=tk.StringVar(root,'All');self.effort=tk.StringVar(root,'All')
        self.provider=tk.StringVar(root,'All');self.session=tk.StringVar(root,'')
        self.device=tk.StringVar(root,'Combined');self.device_id=self.config.get('device');self.device_map={}
        self.custom_start=tk.StringVar(root,datetime.now().date().replace(day=1).isoformat());self.custom_end=tk.StringVar(root,datetime.now().date().isoformat())
        self.status=tk.StringVar(root,'Importing local history…' if auto_start else 'Local records')
        self.sync_status=tk.StringVar(root,'Device sync off')
        self.note=tk.StringVar(root);self.coverage=tk.StringVar(root);self.range_note=tk.StringVar(root)
        self.provider_values={};self._build()
        self.root.attributes('-topmost',bool(self.pinned.get()))
        self.refresh()
        if tray:self._tray()
        if auto_start:self._start_monitor();self._start_sync()
        self.timer=self.root.after(1000,self._poll)
        self.root.bind('<Control-h>',lambda e:self.toggle_history())
        self.root.bind('<F5>',lambda e:self.rescan())
        self.root.bind('<Control-q>',lambda e:self.quit())

    def _build(self):
        self.body=ttk.Frame(self.root,padding=(22,18,22,14));self.body.pack(fill='both',expand=True)
        header=ttk.Frame(self.body);header.pack(fill='x')
        ttk.Label(header,text='Token Ledger',font=('Segoe UI',17,'bold')).pack(side='left')
        ttk.Checkbutton(header,text='Pin',variable=self.pinned,command=self.set_pin).pack(side='right')
        ttk.Label(self.body,text='Codex + Claude Code',style='Muted.TLabel').pack(anchor='w',pady=(3,10))
        toolbar=ttk.Frame(self.body);toolbar.pack(fill='x')
        self.period_box=ttk.Combobox(toolbar,textvariable=self.period,values=PERIODS,state='readonly',width=17)
        self.period_box.pack(side='left');self.period_box.bind('<<ComboboxSelected>>',lambda e:self.change_period())
        ttk.Button(toolbar,text='Refresh',command=self.rescan).pack(side='right')
        self.year_box=ttk.Spinbox(toolbar,from_=2020,to=2100,textvariable=self.year,width=6,command=self.refresh)
        self.year_box.bind('<Return>',lambda e:self.refresh())
        computer_row=ttk.Frame(self.body);computer_row.pack(fill='x',pady=(8,0))
        ttk.Label(computer_row,text='Computer',style='Muted.TLabel').pack(side='left',padx=(0,10))
        self.device_box=ttk.Combobox(computer_row,textvariable=self.device,state='readonly',width=27)
        self.device_box.pack(side='left',fill='x',expand=True)
        self.device_box.bind('<<ComboboxSelected>>',lambda e:self.change_device())
        self.custom_row=ttk.Frame(self.body)
        ttk.Entry(self.custom_row,textvariable=self.custom_start,width=12).pack(side='left')
        ttk.Label(self.custom_row,text=' to ').pack(side='left')
        ttk.Entry(self.custom_row,textvariable=self.custom_end,width=12).pack(side='left')
        ttk.Button(self.custom_row,text='Apply',command=self.refresh).pack(side='left',padx=6)
        self.session_box=ttk.Combobox(self.body,textvariable=self.session,state='readonly')
        self.session_box.bind('<<ComboboxSelected>>',lambda e:self.refresh())
        self.range_label=ttk.Label(self.body,textvariable=self.range_note,style='Muted.TLabel')
        self.range_label.pack(anchor='w',pady=(10,10))
        grid=ttk.Frame(self.body);grid.pack(fill='x')
        grid.columnconfigure(0,weight=1);grid.columnconfigure(1,weight=1);grid.columnconfigure(2,weight=1)
        for col,label in enumerate(('Usage','Tokens','Est. API value')):
            ttk.Label(grid,text=label,style='Muted.TLabel',anchor='w' if col==0 else 'e').grid(row=0,column=col,sticky='ew',pady=(0,10))
        for row,(provider,title,color) in enumerate((('codex','●  Codex',TEAL),('claude','●  Claude Code',RUST),('total','Total',INK)),1):
            vals=(tk.StringVar(self.root,'0'),tk.StringVar(self.root,'$0.00'));self.provider_values[provider]=vals
            font=('Segoe UI',12,'bold' if provider=='total' else 'normal')
            ttk.Label(grid,text=title,foreground=color,font=font).grid(row=row,column=0,sticky='w',pady=6)
            ttk.Label(grid,textvariable=vals[0],font=font,anchor='e').grid(row=row,column=1,sticky='e',padx=8)
            ttk.Label(grid,textvariable=vals[1],font=font,anchor='e').grid(row=row,column=2,sticky='e')
        ttk.Separator(self.body).pack(fill='x',pady=(6,8))
        self.mix=tk.StringVar(self.root)
        ttk.Label(self.body,textvariable=self.mix,style='Muted.TLabel').pack(anchor='w')
        self.activity_label=ttk.Label(self.body,text='Recorded activity · tokens by day',style='Muted.TLabel')
        self.activity_label.pack(anchor='w',pady=(12,6))
        self.chart=tk.Canvas(self.body,height=82,bg=BG,highlightthickness=0)
        self.chart.pack(fill='x');self.chart.bind('<Configure>',lambda e:self.draw_chart())
        self.note_label=ttk.Label(self.body,textvariable=self.note,wraplength=440,foreground=AMBER)
        self.note_label.pack(anchor='w',fill='x',pady=(8,10))
        self.detail=ttk.Frame(self.body)
        filters=ttk.Frame(self.detail);filters.pack(fill='x',pady=(5,10))
        for label,var,attr,width in [('Provider',self.provider,'provider_box',9),('Model',self.model,'model_box',25),('Effort',self.effort,'effort_box',10)]:
            ttk.Label(filters,text=label).pack(side='left',padx=(0,5))
            box=ttk.Combobox(filters,textvariable=var,state='readonly',width=width)
            box.pack(side='left',padx=(0,12));box.bind('<<ComboboxSelected>>',lambda e:self.refresh());setattr(self,attr,box)
        self.provider_box['values']=('All','codex','claude')
        table=ttk.Frame(self.detail);table.pack(fill='both',expand=True)
        cols=('provider','model','effort','tier','tokens','usd')
        self.tree=ttk.Treeview(table,columns=cols,show='headings',height=6)
        for c,label,width in zip(cols,('Provider','Model','Effort','Speed','Tokens','Est. USD'),(80,230,70,85,100,95)):
            self.tree.heading(c,text=label);self.tree.column(c,width=width,minwidth=55,anchor='e' if c in ('tokens','usd') else 'w')
        scroll=ttk.Scrollbar(table,orient='vertical',command=self.tree.yview);self.tree.configure(yscrollcommand=scroll.set)
        scroll.pack(side='right',fill='y');self.tree.pack(side='left',fill='both',expand=True)
        actions=ttk.Frame(self.detail);actions.pack(fill='x',pady=10)
        for label,command in [('Export CSV',self.export),('Back up',self.backup),('Restore backup',self.restore)]:
            ttk.Button(actions,text=label,command=command).pack(side='left',padx=(0,8))
        self.footer=ttk.Frame(self.body);self.footer.pack(before=header,side='bottom',fill='x',pady=(12,0))
        ttk.Label(self.footer,textvariable=self.coverage,style='Muted.TLabel').pack(anchor='w')
        ttk.Label(self.footer,textvariable=self.status,style='Muted.TLabel',wraplength=430).pack(anchor='w',pady=(2,3))
        ttk.Label(self.footer,textvariable=self.sync_status,style='Muted.TLabel',wraplength=430).pack(anchor='w',pady=(0,5))
        buttons=ttk.Frame(self.footer);buttons.pack(fill='x')
        self.history_btn=ttk.Button(buttons,text='History & details',command=self.toggle_history);self.history_btn.pack(side='left')
        ttk.Button(buttons,text='Settings',command=self.settings).pack(side='left',padx=8)
        ttk.Button(buttons,text='Sync',command=self.sync_settings).pack(side='left')
        ttk.Button(buttons,text='Hide',command=self.hide).pack(side='right')

    def _save_config(self):
        path=self.data/'settings.json';tmp=path.with_suffix('.tmp')
        tmp.write_text(json.dumps(self.config,indent=2),encoding='utf-8');os.replace(tmp,path)

    def set_pin(self):
        self.root.attributes('-topmost',self.pinned.get());self.config['pinned']=bool(self.pinned.get());self._save_config()

    def change_device(self):
        self.device_id=self.device_map.get(self.device.get())
        self.config['device']=self.device_id;self._save_config();self.refresh()

    def change_period(self):
        self.year_box.pack_forget();self.custom_row.pack_forget();self.session_box.pack_forget()
        if self.period.get()=='Year':self.year_box.pack(side='left',padx=8)
        if self.period.get()=='Custom':self.custom_row.pack(before=self.range_label,fill='x',pady=(8,0))
        if self.period.get()=='Session':self.session_box.pack(before=self.range_label,fill='x',pady=(8,0))
        if not self.expanded:self.root.geometry('500x750' if self.period.get() in ('Custom','Session') else '500x700')
        self.refresh()

    def _selection(self):
        a,b=period_bounds(self.period.get(),tz=self.config['timezone'],year=self.year.get(),
                          week_start=self.config['week_start'],custom=(self.custom_start.get(),self.custom_end.get()))
        filters={'provider':self.provider.get(),'model':self.model.get(),'effort':self.effort.get(),'device':self.device_id}
        if self.period.get()=='Session':filters['session']=self.session_map.get(self.session.get(),'__no_session__')
        return a,b,filters

    def refresh(self):
        if self.closed:return
        devices=self.store.devices();labels=[d['label'] for d in devices]
        self.device_map={'Combined':None}
        for d in devices:
            label=d['label']
            if labels.count(label)>1 or label=='Combined':label+=f" ({d['id'][:8]})"
            self.device_map[label]=d['id']
        selected=next((label for label,device in self.device_map.items() if device==self.device_id),'Combined')
        self.device.set(selected);self.device_id=self.device_map[selected];self.device_box['values']=list(self.device_map)
        choices=self.store.choices();self.model_box['values']=['All']+choices['models'];self.effort_box['values']=['All']+choices['efforts']
        self.session_map={f"{r['provider']} · {datetime.fromtimestamp(r['last'],ZoneInfo(self.config['timezone'])):%b %d %H:%M} · {r['session'][:12]}":r['session'] for r in choices['sessions']}
        self.session_box['values']=list(self.session_map)
        if self.period.get()=='Session' and self.session.get() not in self.session_map:
            self.session.set(next(iter(self.session_map),''))
        try:a,b,filters=self._selection()
        except (ValueError,KeyError):self.note.set('Enter a valid year or dates in YYYY-MM-DD format.');return
        self.report=self.store.report(a,b,**filters)
        r=self.report
        for provider in ('codex','claude','total'):
            value=r['total'] if provider=='total' else r['providers'][provider]
            self.provider_values[provider][0].set(compact_number(value['tokens']))
            cost=money(value['usd'])
            if value['unpriced']:cost=cost+' + ?' if value['unpriced']<value['requests'] else 'Unpriced'
            self.provider_values[provider][1].set(cost)
        t=r['total'];self.mix.set(f"Input {compact_number(t['input'])}   ·   Cache {compact_number(t['cache_read']+t['cache_write']+t['cache_write_long'])}   ·   Output {compact_number(t['output'])}")
        if not t['requests']:note='No recorded usage in this period. Try All time or check your source folders.'
        else:
            note='Estimated API value in USD · not a subscription bill.'
            if t['unpriced']:note+=f" {t['unpriced']:,} records have no verified price."
            if t['assumed']:note+=' Some rate details are assumed.'
        if r['errors']:note+=f" {r['errors']:,} unreadable/oversize log lines."
        if self.config_error:note+=' '+self.config_error
        self.note.set(note)
        if r['since']:
            since=datetime.fromtimestamp(r['since'],ZoneInfo(self.config['timezone'])).strftime('%b %d, %Y')
            self.coverage.set(f"Recorded since {since} · {r['recorded']:,} usage records")
        else:self.coverage.set('Local history · imports available logs only')
        if self.period.get() in ('All time','Session'):label='All retained records' if self.period.get()=='All time' else 'Selected conversation'
        else:
            zone=ZoneInfo(self.config['timezone']);label=f"{datetime.fromtimestamp(a,zone):%b %d, %Y} — {datetime.fromtimestamp(b-1,zone):%b %d, %Y}"
        self.range_note.set(label+'  ·  '+self.config['timezone'])
        for item in self.tree.get_children():self.tree.delete(item)
        for row in r['breakdown']:
            self.tree.insert('','end',values=(row['provider'],row['model'],row['effort'],row['tier'],f"{row['tokens']:,}",money(row['usd'])+(' + ?' if row['unpriced'] else '')))
        self.draw_chart()
        if self.tray:self.tray.title=f"Token Ledger · {self.period.get()} · {compact_number(t['tokens'])} tokens · {money(t['usd'])}{' + unpriced' if t['unpriced'] else ''}"

    def draw_chart(self):
        if not self.report:return
        c=self.chart;c.delete('all');width=max(c.winfo_width(),430);height=82
        days=list(self.report['days'].items())
        if not days:
            c.create_line(0,60,width,60,fill=LINE);c.create_text(width/2,32,text='Activity appears as logs arrive',fill=MUTED,font=('Segoe UI',10));return
        if len(days)>45:
            months={}
            for d,v in days:
                m=d[:7];months.setdefault(m,{'codex':0,'claude':0})
                for p in ('codex','claude'):months[m][p]+=v[p]
            days=list(months.items())
        peak=max(v['codex']+v['claude'] for _,v in days) or 1
        step=width/len(days);bar=max(2,min(24,step-3))
        for i,(d,v) in enumerate(days):
            x=i*step+(step-bar)/2;h1=48*v['codex']/peak;h2=48*v['claude']/peak
            c.create_rectangle(x,58-h1,x+bar,58,fill=TEAL,width=0)
            c.create_rectangle(x,58-h1-h2,x+bar,58-h1,fill=RUST,width=0)
        c.create_text(0,76,text=days[0][0],anchor='w',fill=MUTED,font=('Segoe UI',9))
        c.create_text(width,76,text=days[-1][0],anchor='e',fill=MUTED,font=('Segoe UI',9))

    def toggle_history(self):
        self.expanded=not self.expanded
        if self.expanded:
            screen_w=self.root.winfo_screenwidth();screen_h=self.root.winfo_screenheight()
            width=min(880,screen_w-40);height=min(890,screen_h-100)
            x=max(0,min(self.root.winfo_x(),screen_w-width-20))
            y=max(0,min(self.root.winfo_y(),screen_h-height-80))
            self.root.minsize(min(800,width),min(780,height))
            self.root.geometry(f'{width}x{height}+{x}+{y}')
            self.chart.pack_forget();self.activity_label.pack_forget()
            self.detail.pack(fill='both',expand=True)
            self.history_btn.configure(text='Compact view')
        else:
            self.detail.pack_forget();self.root.minsize(480,700);self.root.geometry('500x700')
            self.activity_label.pack(before=self.note_label,anchor='w',pady=(12,6))
            self.chart.pack(before=self.note_label,fill='x')
            self.provider.set('All');self.model.set('All');self.effort.set('All')
            self.history_btn.configure(text='History & details')
        self.refresh()

    def _start_monitor(self):
        self.monitor=Monitor(self.data/'ledger.sqlite',self.book,self.config['roots'],self.queue.put,
                             debounce=self.config['delay'],tz=self.config['timezone'])
        self.monitor.start()

    def _poll(self):
        if self.closed:return
        refresh=False
        while True:
            try:item=self.queue.get_nowait()
            except queue.Empty:break
            kind=item['kind']
            if kind in ('ready','updated'):
                self.last_update=datetime.now(ZoneInfo(self.config['timezone'])).strftime('%H:%M:%S')
                m=item['metrics'];text=f"Watching {m['files']} log files · updated {self.last_update}"
                if m['unsupported']:text+=f" · {m['unsupported']} compressed logs not imported"
                if m['errors']:text+=f" · {m['errors']} import errors"
                self.status.set(text);refresh=True
            elif kind in ('error','warning','progress'):self.status.set(item['text'])
            elif kind=='sync':
                last=item.get('last_success')
                last=datetime.fromisoformat(last).astimezone(ZoneInfo(self.config['timezone'])).strftime('%b %d %H:%M') if last else 'never'
                if item['ok']:self.sync_status.set(f"Drive synced {last} · {item.get('peers',0)} other computer(s)")
                else:self.sync_status.set(f'Drive sync will retry · last success {last}')
                refresh=True
            elif kind=='tray_failed':
                self.tray=None;self.show();self.status.set('Tray unavailable · Hide minimizes to the taskbar')
            elif kind=='show':self.show()
            elif kind=='quit':self.quit();return
        day=datetime.now(ZoneInfo(self.config['timezone'])).date().isoformat()
        if day!=self.last_day:self.last_day=day;refresh=True
        if refresh:self.refresh()
        self.timer=self.root.after(1000 if self.root.state()!='withdrawn' else 3000,self._poll)

    def rescan(self):
        if self.monitor:self.status.set('Checking for changed logs…');self.monitor.request_scan()
        else:self.refresh()

    def _tray(self):
        try:
            import pystray
            from PIL import Image,ImageDraw
            icon=Image.new('RGBA',(64,64),(37,37,37,255));draw=ImageDraw.Draw(icon)
            for x,y,color in ((13,31,TEAL),(28,15,'#d2a34b'),(43,24,RUST)):draw.rounded_rectangle((x,y,x+8,50),radius=2,fill=color)
            self.tray=pystray.Icon('TokenLedger',icon,'Token Ledger',pystray.Menu(
                pystray.MenuItem('Show Token Ledger',lambda:self.queue.put({'kind':'show'}),default=True),
                pystray.MenuItem('Quit',lambda:self.queue.put({'kind':'quit'}))))
            icon_instance=self.tray
            def run_tray():
                try:icon_instance.run()
                except Exception:self.queue.put({'kind':'tray_failed'})
            threading.Thread(target=run_tray,name='ledger-tray',daemon=True).start()
        except Exception:self.tray=None

    def hide(self):
        if self.tray:self.root.withdraw()
        else:self.root.iconify()

    def show(self):
        self.root.deiconify();self.root.lift();self.refresh()

    def export(self,path=None):
        path=path or filedialog.asksaveasfilename(parent=self.root,title='Export selected usage',defaultextension='.csv',filetypes=[('CSV','*.csv')])
        if path:
            try:a,b,f=self._selection();self.store.export(path,a,b,**f);self.status.set('Export saved · selected period and filters')
            except Exception as e:messagebox.showerror('Export failed',str(e),parent=self.root)

    def backup(self,path=None):
        path=path or filedialog.asksaveasfilename(parent=self.root,title='Back up all history',initialfile='token-ledger-backup.sqlite',defaultextension='.sqlite',filetypes=[('SQLite backup','*.sqlite')])
        if path:
            try:self.store.backup(path);self.status.set('All recorded history backed up')
            except Exception as e:messagebox.showerror('Backup failed',str(e),parent=self.root)

    def restore(self,path=None):
        path=path or filedialog.askopenfilename(parent=self.root,title='Merge a Token Ledger backup',filetypes=[('SQLite backup','*.sqlite')])
        if path:
            try:self.store.restore(path);self.refresh();self.status.set('Backup merged · existing history preserved')
            except Exception as e:messagebox.showerror('Restore failed',str(e),parent=self.root)

    def settings(self):
        dialog=tk.Toplevel(self.root);dialog.title('Token Ledger settings');dialog.geometry('640x650');dialog.configure(bg=BG)
        panel=ttk.Frame(dialog,padding=20);panel.pack(fill='both',expand=True)
        ttk.Label(panel,text='Local sources & display',font=('Segoe UI',15,'bold')).pack(anchor='w',pady=(0,12))
        ttk.Label(panel,text='One folder per line. Source logs are read only.',style='Muted.TLabel').pack(anchor='w')
        boxes={}
        for p,label in [('codex','Codex folders'),('claude','Claude Code folders')]:
            ttk.Label(panel,text=label).pack(anchor='w',pady=(12,4))
            box=tk.Text(panel,height=3,font=('Segoe UI',9),wrap='none',relief='solid',bd=1)
            box.pack(fill='x');box.insert('1.0','\n'.join(r for source,r in self.config['roots'] if source==p));boxes[p]=box
        row=ttk.Frame(panel);row.pack(fill='x',pady=14)
        ttk.Label(row,text='Timezone').grid(row=0,column=0,sticky='w',padx=(0,8))
        zone=tk.StringVar(dialog,self.config['timezone']);ttk.Entry(row,textvariable=zone,width=25).grid(row=0,column=1,sticky='w')
        ttk.Label(row,text='Week starts').grid(row=1,column=0,sticky='w',pady=8)
        week=tk.StringVar(dialog,'Monday' if self.config['week_start']==0 else 'Sunday')
        ttk.Combobox(row,textvariable=week,values=['Monday','Sunday'],state='readonly',width=22).grid(row=1,column=1,sticky='w')
        ttk.Label(row,text='Update delay (seconds)').grid(row=2,column=0,sticky='w',padx=(0,8))
        delay=tk.StringVar(dialog,str(self.config['delay']));ttk.Combobox(row,textvariable=delay,values=['1','2','5','10'],state='readonly',width=22).grid(row=2,column=1,sticky='w')
        from .startup import Startup
        startup=Startup(sys.executable,self.data)
        start_enabled=tk.BooleanVar(dialog,startup.enabled() if getattr(sys,'frozen',False) else False)
        startup_box=ttk.Checkbutton(panel,text='Start at Windows sign-in',variable=start_enabled)
        startup_box.pack(anchor='w')
        if not getattr(sys,'frozen',False):startup_box.state(['disabled'])
        ttk.Label(panel,text=f'Rate card updated {self.book.version}. Edit pricing.json to add a model,\nthen Reload prices. Existing tokens are revalued at that rate card.',style='Muted.TLabel',wraplength=580).pack(anchor='w',pady=10)
        buttons=ttk.Frame(panel);buttons.pack(fill='x')
        ttk.Button(buttons,text='Open data folder',command=lambda:os.startfile(str(self.data))).pack(side='left')
        ttk.Button(buttons,text='Reload prices',command=self.reload_prices).pack(side='left',padx=8)
        error=tk.StringVar(dialog);ttk.Label(panel,textvariable=error,foreground=RUST,wraplength=580).pack(anchor='w',pady=8)
        def save():
            try:
                ZoneInfo(zone.get());seconds=float(delay.get())
                if not 1<=seconds<=10:raise ValueError('Choose an update delay between 1 and 10 seconds')
                roots=[(p,str(Path(line.strip()).expanduser().resolve())) for p,box in boxes.items() for line in box.get('1.0','end').splitlines() if line.strip()]
                if any(not Path(r).is_dir() for p,r in roots):raise ValueError('Each source folder must exist. Remove unavailable folders or correct their paths.')
                if getattr(sys,'frozen',False):startup.configure(start_enabled.get())
                if self.monitor:self.monitor.stop()
                self.config.update(timezone=zone.get(),week_start=0 if week.get()=='Monday' else 6,delay=seconds,roots=roots)
                self._save_config();self.store.tz=zone.get()
                with self.store.db:
                    for r in self.store.db.execute('SELECT key,ts FROM events').fetchall():
                        self.store.db.execute('UPDATE events SET day=? WHERE key=?',(datetime.fromtimestamp(r['ts'],ZoneInfo(zone.get())).date().isoformat(),r['key']))
                self._start_monitor();self.refresh();dialog.destroy()
            except Exception as e:error.set(str(e))
        ttk.Button(panel,text='Save settings',command=save).pack(anchor='e',pady=8)

    def reload_prices(self):
        try:
            book=PriceBook(json.loads((self.data/'pricing.json').read_text(encoding='utf-8')))
            if self.monitor:self.monitor.stop()
            self.store.reprice(book);self.book=book;self._start_monitor();self.refresh()
            self.status.set('Prices reloaded · retained tokens revalued')
        except Exception as e:messagebox.showerror('Invalid price table',str(e),parent=self.root)

    def _start_sync(self):
        if self.syncer:self.syncer.stop();self.syncer=None
        try:
            path=self.data/'sync.json'
            config=json.loads(path.read_text(encoding='utf-8')) if path.exists() else {}
            if config.get('enabled'):
                self.syncer=SyncWorker(self.data,config,self.queue.put)
                self.sync_status.set('Connecting to Drive…');self.syncer.start()
            else:self.sync_status.set('Device sync off')
        except (OSError,ValueError,KeyError):self.sync_status.set('Sync needs setup · open Sync')

    def sync_settings(self):
        dialog=tk.Toplevel(self.root);dialog.title('Device sync');dialog.geometry('630x530');dialog.minsize(600,500)
        panel=ttk.Frame(dialog,padding=20);panel.pack(fill='both',expand=True)
        config={'enabled':False,'label':'Computer','remote':'drive:TokenLedgerSync/v1',
                'executable':shutil.which('rclone') or '', 'config_file':'','interval':300}
        path=self.data/'sync.json'
        try:
            if path.exists():config.update(json.loads(path.read_text(encoding='utf-8')))
        except (OSError,ValueError):pass
        enabled=tk.BooleanVar(dialog,config['enabled'])
        ttk.Checkbutton(panel,text='Automatically sync through Google Drive',variable=enabled).pack(anchor='w')
        ttk.Label(panel,text='Each computer keeps its own ledger. Only usage metadata is shared.\nUse the same remote folder and a different device name on each computer.',style='Muted.TLabel',wraplength=580).pack(anchor='w',pady=10)
        fields={}
        for key,label in [('label','This computer'),('remote','Drive remote and folder'),('executable','Rclone executable'),('config_file','Rclone config path (blank uses its default)')]:
            ttk.Label(panel,text=label).pack(anchor='w',pady=(7,0))
            value=tk.StringVar(dialog,str(config[key]));fields[key]=value
            ttk.Entry(panel,textvariable=value).pack(fill='x',pady=(2,0))
        ttk.Label(panel,text='Syncs every five minutes; failed transfers retry less often.\nLocal tracking continues while offline. The lab computer needs its own rclone login.',style='Muted.TLabel',wraplength=580).pack(anchor='w',pady=12)
        error=tk.StringVar(dialog)
        status_path=self.data/'sync-status.json'
        try:
            if status_path.exists():error.set(json.loads(status_path.read_text(encoding='utf-8')).get('error',''))
        except (OSError,ValueError):pass
        ttk.Label(panel,textvariable=error,foreground=RUST,wraplength=580).pack(anchor='w')
        actions=ttk.Frame(panel);actions.pack(side='bottom',fill='x',pady=8)
        ttk.Button(actions,text='Sync now',command=lambda:self.syncer.wake.set(),state='normal' if self.syncer else 'disabled').pack(side='left')
        def save():
            try:
                values={k:v.get().strip() for k,v in fields.items()}
                values.update(enabled=enabled.get(),interval=300)
                if values['enabled']:values=validate_config(values)
                temporary=path.with_suffix('.tmp');temporary.write_text(json.dumps(values,indent=2),encoding='utf-8');os.replace(temporary,path)
                self._start_sync();dialog.destroy()
            except (OSError,ValueError) as exc:error.set(str(exc))
        ttk.Button(actions,text='Save sync settings',command=save).pack(side='right')

    def quit(self):
        if self.closed:return
        self.closed=True
        if hasattr(self,'timer'):self.root.after_cancel(self.timer)
        if not self.expanded:self.config['geometry']=self.root.geometry()
        self._save_config()
        if self.syncer:self.syncer.stop()
        if self.monitor:self.monitor.stop()
        if self.tray:self.tray.stop()
        self.store.close();self.root.destroy()
