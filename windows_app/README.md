# VYNL for Windows

Windows packaging and run scripts for the same desktop app as macOS
(`python_receiver/vynl_now_playing.py`). The code has Windows branches (Sound
settings via `ms-settings:sound`, `%APPDATA%`/`%LOCALAPPDATA%` paths, DWM dark
mode and rounded corners) and shares every receiver, pairing, Cast and
recognition module with macOS.

> **Status (v0.14.0): never run.** Neither the source run nor `build_windows.ps1`
> has been executed on Windows for this release. Expect to find issues; please
> report them with the log file below.

## Run from source

Requires Python 3.11 with "Add Python to PATH".

```cmd
cd windows_app
python -m venv .venv-windows
.venv-windows\Scripts\activate
pip install -r requirements-windows.txt
python ..\python_receiver\vynl_now_playing.py
```

`run_windows.bat` starts the app with `.venv-windows` if present, else the
`python` on PATH. `--demo` shows the lyrics demo. The terminal receiver also
works: `python ..\python_receiver\vynl_receiver.py` (needs only
`..\python_receiver\requirements.txt`).

Allow the app through Windows Defender Firewall on private networks: inbound UDP
5004 (VYNL audio/ACKs) and TCP 8766 (Google Cast pulls the MP3 stream).

## Build `VYNL.exe`

```powershell
cd windows_app
.\build_windows.ps1        # or double-click build_windows.bat
```

Creates a fresh venv in `windows_app\build\venv`, installs
`python_receiver\requirements-now-playing.txt` plus PyInstaller 6.22.3, and
builds `VYNL.spec`. Output: `windows_app\dist\VYNL\VYNL.exe` — distribute the
whole `dist\VYNL\` folder. Overrides: `$env:VYNL_PYTHON` (default `py -3.11`,
else `python`), `$env:PYINSTALLER_VERSION`, `$env:VYNL_KEEP_VENV = "1"`. The
build is unsigned, so SmartScreen warns on first launch.

## Files

| What | Where |
|---|---|
| Settings, `pairing.json`, Spotify `spotify.json` | `%APPDATA%\VYNL\` |
| Log of the built app (stdout/stderr, tracebacks) | `%LOCALAPPDATA%\VYNL\logs\vynl.log` (rotated at 5 MB) |

Nothing is written to the install folder. Pairing, Settings and Speakers work as
described in [python_receiver/README.md](../python_receiver/README.md); "Choose
Output" opens Windows Sound settings, then "Use Selected Output" re-opens the
audio stream on the new default device. AirPlay is macOS-only.
