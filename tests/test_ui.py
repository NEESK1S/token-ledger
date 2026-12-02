import unittest
import tempfile
import tkinter as tk
from pathlib import Path
from test_core import claude
import json
try:
    from ledger.ui import App,compact_number,money
except ImportError:
    App=compact_number=money=None

class UITests(unittest.TestCase):
    def setUp(self):
        self.assertIsNotNone(App,'Desktop interface has not been implemented')
        self.tmp=tempfile.TemporaryDirectory();self.root=tk.Tk();self.root.withdraw()
        self.app=App(self.root,Path(self.tmp.name),roots=[],auto_start=False,tray=False)

    def tearDown(self):
        if hasattr(self,'app'):self.app.quit();self.tmp.cleanup()

    def test_default_period_and_readable_empty_state(self):
        self.assertEqual(self.app.period.get(),'Today')
        self.assertIn('No recorded usage',self.app.note.get())

    def test_totals_refresh_from_real_ledger(self):
        f=Path(self.tmp.name)/'fixture.jsonl';f.write_text(json.dumps(claude())+'\n')
        self.app.store.ingest(f,'claude');self.app.period.set('All time');self.app.refresh()
        self.assertEqual(self.app.report['total']['tokens'],350)
        self.assertEqual(self.app.provider_values['claude'][0].get(),'350')

    def test_computer_filter_changes_totals_costs_chart_history_and_export(self):
        from ledger.sync import Exchange
        from ledger.storage import Store
        from ledger.core import Parser
        self.assertTrue(hasattr(self.app,'device_box'),'Computer filter has not been implemented')
        remote=Store(Path(self.tmp.name)/'remote.sqlite',self.app.book)
        try:
            with self.app.store.db:self.app.store._put(Parser('claude','local').feed(claude(mid='local')))
            with remote.db:remote._put(Parser('claude','remote').feed(claude(mid='lab',output=40)))
            x=Exchange(self.app.store,Path(self.tmp.name)/'local','Personal laptop');x.export()
            y=Exchange(remote,Path(self.tmp.name)/'remote','Lab PC');x.receive(y.export())
            self.app.period.set('All time');self.app.refresh()
            self.assertEqual(set(self.app.device_box['values']),{'Combined','Personal laptop','Lab PC'})
            self.assertEqual(self.app.report['total']['tokens'],720)
            self.app.device.set('Lab PC');self.app.change_device()
            expected=self.app.store.report(0,4102444800,device=y.device)
            self.assertEqual(self.app.report,expected)
            self.assertEqual(self.app.provider_values['total'][1].get(),money(expected['total']['usd']))
            self.assertEqual(len(self.app.tree.get_children()),1)
            path=Path(self.tmp.name)/'selected.csv';self.app.export(path)
            self.assertEqual(len(path.read_text(encoding='utf-8-sig').splitlines()),2)
            self.assertEqual(self.app.config['device'],y.device)
            self.app.toggle_history();self.app.toggle_history()
            self.assertEqual(self.app.device.get(),'Lab PC')
        finally:remote.close()

    def test_history_toggle_and_filter(self):
        self.app.toggle_history();self.root.update_idletasks()
        self.assertTrue(self.app.expanded)
        self.app.model.set('absent');self.app.refresh()
        self.assertEqual(self.app.report['total']['tokens'],0)
        self.app.toggle_history();self.assertFalse(self.app.expanded)
        self.assertEqual(self.app.model.get(),'All')

    def test_pin_persists(self):
        self.app.pinned.set(True);self.app.set_pin()
        self.assertTrue(self.app.config['pinned'])
        self.assertTrue((Path(self.tmp.name)/'settings.json').exists())

    def test_background_construction_does_not_show_popup(self):
        self.assertEqual(self.root.state(),'withdrawn')

    def test_settings_contains_startup_control_and_save_button(self):
        self.app.settings();self.root.update()
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        labels=[str(w.cget('text')) for w in children(self.root) if 'text' in w.keys()]
        self.assertIn('Start at Windows sign-in',labels)
        self.assertIn('Save settings',labels)

    def test_sync_dialog_saves_disabled_config_without_starting_transfer(self):
        self.assertTrue(hasattr(self.app,'sync_settings'),'Sync controls have not been implemented')
        self.app.sync_settings();self.root.update()
        def children(widget):
            for child in widget.winfo_children():
                yield child
                yield from children(child)
        buttons=[w for w in children(self.root) if 'text' in w.keys() and str(w.cget('text'))=='Save sync settings']
        self.assertEqual(len(buttons),1);buttons[0].invoke()
        config=json.loads((Path(self.tmp.name)/'sync.json').read_text())
        self.assertFalse(config['enabled']);self.assertIsNone(self.app.syncer)

    def test_sync_result_refreshes_totals_and_shows_last_success(self):
        self.assertTrue(hasattr(self.app,'sync_status'),'Sync status has not been implemented')
        self.app.queue.put(dict(kind='sync',ok=True,last_success='2026-11-11T12:00:00+00:00',peers=1,changed=1))
        self.root.after_cancel(self.app.timer);self.app._poll()
        self.assertIn('1 other computer',self.app.sync_status.get())
        self.app.queue.put(dict(kind='sync',ok=False,last_success='2026-11-11T12:00:00+00:00',error='offline'))
        self.root.after_cancel(self.app.timer);self.app._poll()
        self.assertIn('retry',self.app.sync_status.get())

    def test_periods_include_year_lifetime_session_custom(self):
        self.assertTrue({'Today','This week','This month','This year','Year','All time','Session','Custom'}<=set(self.app.period_box['values']))

    def test_number_formatting(self):
        self.assertEqual(compact_number(1200000),'1.20M')
        self.assertEqual(money(.001),'$0.0010')

    def test_tray_failure_clears_tray_and_shows_window(self):
        self.app.tray=object()
        self.app.queue.put({'kind':'tray_failed'})
        self.root.after_cancel(self.app.timer)
        self.app._poll()
        self.assertIsNone(self.app.tray)
        self.assertNotEqual(self.root.state(),'withdrawn')

    def test_compact_and_history_layout_keep_controls_visible(self):
        self.root.deiconify();self.root.update()
        for expanded in (False,True):
            if expanded:self.app.toggle_history();self.root.update()
            for widget in (self.app.period_box,self.app.history_btn,self.app.note_label):
                self.assertTrue(widget.winfo_ismapped(),str(widget))
                self.assertGreaterEqual(widget.winfo_height(),widget.winfo_reqheight(),str(widget))
            if expanded:self.assertGreater(self.app.tree.winfo_height(),140)
            else:self.assertEqual(self.app.chart.winfo_height(),82)

    def test_history_expansion_stays_above_taskbar_when_popup_starts_low(self):
        self.root.geometry('500x660+80+350');self.root.deiconify();self.root.update()
        self.app.toggle_history();self.root.update()
        bottom=self.app.history_btn.winfo_rooty()+self.app.history_btn.winfo_height()
        self.assertLessEqual(bottom,self.root.winfo_screenheight()-48)

    def test_live_watcher_updates_visible_total(self):
        import time
        folder=Path(self.tmp.name)/'logs';folder.mkdir()
        self.app.config['roots']=[('claude',str(folder))]
        self.app.period.set('All time');self.app._start_monitor()
        self.root.deiconify()
        (folder/'live.jsonl').write_text(json.dumps(claude())+'\n')
        end=time.monotonic()+8
        while time.monotonic()<end and self.app.provider_values['claude'][0].get()!='350':
            self.root.update();time.sleep(.08)
        self.assertEqual(self.app.provider_values['claude'][0].get(),'350')

if __name__=='__main__':unittest.main()
