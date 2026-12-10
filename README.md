# Support

* If you like my work, you can support me through https://ko-fi.com/DualTachyon

# at168-flasher.py

This lets you flash raw (custom) firmware to the AnyTone D168UV. It might work with other AnyTone models, but not tested. Base address is assumed to be 0x08004000. It was tested on Windows only.

It also accepts official firmware packages (`.CDD` + `.CDI` + `.spi`, as
shipped by AnyTone). Official images are split into several segments that go
to different flash addresses (usually 0x08004000 and 0x08020000); the `.CDI`
lists them, so it must sit next to the `.CDD` with the same name. Pass any of
the package files and the rest are found automatically:

    python at168-flasher.py COM3 DL168UV_V1.08b_20251017.CDD

The model in the `.spi` is checked and anything not for the D168UV is refused.
Raw `.bin` files are still flashed at 0x08004000.

# Web flasher

`docs/` contains a browser version (flash firmware, backup and restore
calibration, install license) built on the Web Serial API. It needs Chrome or Edge and must
be served over https or from localhost. On Android, Chrome lists no wired
serial ports on most phones, so the page talks to the radio's built-in USB
(CDC-ACM, `2e3c:5740`) over WebUSB instead; connect it with a USB-C OTG cable.

    cd docs
    python -m http.server 8000

Then open http://localhost:8000 and click **Select port...**. For official
firmware, pick the `.zip` as downloaded, or select the `.CDD`, `.CDI` and `.spi`
together.

# Restoring calibration

Both the desktop GUI and the web flasher can write a calibration backup (the
2048-byte `-calibration.bin` and 512-byte `-device-info.bin` files made by
**Backup calibration**) back to the radio from the **Restore calibration**
tab. The radio must be in update mode first: power it off, hold PTT+PF2 and
power it on. Power-cycle the radio when the restore finishes. Only restore a
backup taken from the same radio.

# Running from source

Requires Python 3.9+.

    pip install -r requirements.txt
    python at168-flasher-gui.py

# Building a standalone executable

The GUI can be packaged into a single self-contained executable with
[PyInstaller](https://pyinstaller.org). PyInstaller cannot cross-compile, so
run it on the OS you want to build for:

    pip install -r requirements.txt pyinstaller
    pyinstaller at168-flasher.spec

The result appears in `dist/` (`AT168-Flasher` on Linux/macOS,
`AT168-Flasher.exe` on Windows).

# Releases

Pushing a version tag builds all three platforms in GitHub Actions and
attaches the binaries to a GitHub Release:

    git tag v1.0.0
    git push origin v1.0.0

Every push to `main` also builds the three executables and uploads them as CI
artifacts (see the **Actions** tab). Note: macOS and Windows binaries are
unsigned, so users may need to bypass Gatekeeper / SmartScreen on first launch.

# License

Copyright 2025 Dual Tachyon
https://github.com/DualTachyon

Licensed under the Apache License, Version 2.0 (the "License");
you may not use this file except in compliance with the License.
You may obtain a copy of the License at

    http://www.apache.org/licenses/LICENSE-2.0

    Unless required by applicable law or agreed to in writing, software
    distributed under the License is distributed on an "AS IS" BASIS,
    WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
    See the License for the specific language governing permissions and
    limitations under the License.

