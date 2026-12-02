"""Per-user Windows sign-in startup; no service, task scheduler, or elevation."""
from pathlib import Path
import subprocess


class Startup:
    KEY=r'Software\Microsoft\Windows\CurrentVersion\Run'
    NAME='TokenLedger'

    def __init__(self,executable,data,registry=None):
        if registry is None:
            import winreg
            registry=winreg
        self.registry=registry
        self.command=subprocess.list2cmdline([str(Path(executable).resolve()),'--background','--data-dir',str(Path(data).resolve())])

    def enabled(self):
        r=self.registry
        try:
            with r.OpenKey(r.HKEY_CURRENT_USER,self.KEY,0,r.KEY_READ) as key:
                return r.QueryValueEx(key,self.NAME)[0]==self.command
        except FileNotFoundError:return False

    def configure(self,enabled):
        r=self.registry
        with r.CreateKeyEx(r.HKEY_CURRENT_USER,self.KEY,0,r.KEY_SET_VALUE) as key:
            if enabled:r.SetValueEx(key,self.NAME,0,r.REG_SZ,self.command)
            else:
                try:r.DeleteValue(key,self.NAME)
                except FileNotFoundError:pass
