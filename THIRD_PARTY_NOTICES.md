# Third-party notices

Kotletka Coordinator 2.0 has a native Win32/Direct2D frontend. The release
does not contain Qt, PySide6, QFluentWidgets, WebView2, or a browser runtime.

The release contains or is produced with the following third-party software:

- **CPython 3.12 runtime** — Python Software Foundation License Version 2.
  <https://docs.python.org/3/license.html>
- **PyInstaller 6.21 bootloader and runtime hooks** — GPL-2.0-or-later with
  the PyInstaller Bootloader Exception; runtime hooks are Apache-2.0.
  <https://pyinstaller.org/en/stable/license.html>
- **NumPy 2.3.5** — BSD-3-Clause and the bundled dependency licences.
  Used by the offline ID/SOF/hop search, loaded only when optimisation starts.
  The complete wheel notices are included in the private runtime under
  `numpy-2.3.5.dist-info/LICENSE.txt`.
Project source code and firmware components retain their own license notices.
