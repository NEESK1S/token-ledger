# Third-party components

Token Ledger's application code is original. The design drew inspiration from Tally, ccusage and other native usage trackers.

The portable build includes Python 3.11.15 and Tcl/Tk 8.6.12, plus these packages:

| Component | Version | License / source |
|---|---|---|
| watchdog | 6.0.0 | Apache-2.0 · https://github.com/gorakhargosh/watchdog |
| pystray | 0.19.5 | LGPL-3.0-or-later · https://github.com/moses-palmer/pystray |
| Pillow | 13.0.0 | MIT-CMU and bundled codec notices · https://github.com/python-pillow/Pillow |
| tzdata | 2026.6 | Apache-2.0; underlying timezone database notices · https://github.com/python/tzdata |
| zstandard | 0.25.0 | BSD-3-Clause · https://github.com/indygreg/python-zstandard |
| six | 1.17.0 | MIT · https://github.com/benjaminp/six |
| PyInstaller bootloader | 6.22.3 | GPL with distribution exception · https://pyinstaller.org/ |

Full available license texts are in `licenses`. Python's license file includes its bundled third-party notices; Pillow's includes its bundled native-library notices. Tk's license is also retained in `_internal/_tk_data/license.terms`. The unmodified pystray Python source is included under `third-party-source/pystray`, with its LGPL license in `licenses/pystray-COPYING.LGPL`. To rebuild with a modified pystray, install that version in the build environment in place of the pinned version and run the build command from README.md. You may modify the library and reverse engineer the combined build to debug library modifications under the LGPL. PyInstaller's license text includes the GPL and its bootloader distribution exception.

psutil 7.2.2 is used only for performance tests and is not a runtime dependency of the application.
