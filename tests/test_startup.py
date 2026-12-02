import unittest
from pathlib import Path
from unittest.mock import MagicMock
try:
    from ledger.startup import Startup
except ImportError:Startup=None

class StartupTests(unittest.TestCase):
    def test_enable_quotes_paths_and_uses_background_mode(self):
        self.assertIsNotNone(Startup)
        registry=MagicMock();s=Startup(Path('C:/A folder/TokenLedger.exe'),Path('C:/A folder/data'),registry)
        s.configure(True)
        args=registry.SetValueEx.call_args.args
        self.assertEqual(args[1],'TokenLedger');self.assertIn('"C:\\A folder\\TokenLedger.exe"',args[4])
        self.assertIn('--background',args[4]);self.assertIn('--data-dir',args[4])
    def test_disable_removes_only_our_value(self):
        self.assertIsNotNone(Startup)
        registry=MagicMock();s=Startup(Path('C:/x.exe'),Path('C:/data'),registry);s.configure(False)
        self.assertEqual(registry.DeleteValue.call_args.args[1],'TokenLedger')
        registry.DeleteKey.assert_not_called()
    def test_enabled_compares_the_registered_command(self):
        self.assertIsNotNone(Startup)
        registry=MagicMock();s=Startup(Path('C:/x.exe'),Path('C:/data'),registry)
        registry.QueryValueEx.return_value=(s.command,1);self.assertTrue(s.enabled())
        registry.QueryValueEx.return_value=('another executable',1);self.assertFalse(s.enabled())

if __name__=='__main__':unittest.main()
