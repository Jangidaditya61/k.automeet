"""OBS Auto Record, employee edition: records meetings by itself and sends each recording to the central server.

Starts and stops OBS recording by itself when a meeting is happening on this PC (Zoom, Teams, Google Meet,
Bitrix24, WhatsApp... desktop apps AND meetings in Chrome / Edge / Firefox tabs), like Granola does.
A meeting is "happening" while an app (or the browser) holds the microphone:
  - desktop app: recording starts when it takes the microphone and stops after it lets go (e.g. you leave or close it)
  - browser tab: Windows reports the browser as one app, so recording starts when any tab takes the microphone and
    stops after the last tab that used it is closed or the call ends (the browser then frees the microphone)
OBS saves the video in the Recordings folder next to this folder. After the meeting, uploader.py sends it to the
central server (upload_url and upload_key in obs_autorecord.json) and keeps a local copy for a few days.

    python obs_autorecord.py --setup    one-time: turn on OBS's WebSocket server and set the Recordings folder
                                        (OBS must be closed while this runs)
    python obs_autorecord.py            run (leave it open; use pythonw.exe to run without a window)
    python obs_autorecord.py --check    test the OBS connection, the server, and show what is detected right now
    python obs_autorecord.py --upload-now   send the finished recordings that are waiting, then exit

Easiest: double-click Install-AutoRecord.bat in this folder (does all of the above and starts it at every sign-in).
Needs: Windows and Python 3.8+ (the installer brings its own Python). No third-party packages.
Settings (optional): obs_autorecord.json next to this file. The OBS port and password are read from the portable
OBS's own settings, so there is nothing to copy; the OBS_WS_PASSWORD environment variable overrides the password.
"""
from __future__ import annotations

import argparse
import csv
import json
import logging
import logging.handlers
import os
import re
import secrets
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Callable, Optional

import obsws_lite
import uploader

try:
    import winreg
except ImportError:  # not Windows: only the tests use this module there
    winreg = None

__version__ = "3.0.0"
log = logging.getLogger("obs-autorecord")

MIC_KEY = r"Software\Microsoft\Windows\CurrentVersion\CapabilityAccessManager\ConsentStore\microphone"
STALE_MIC_HOURS = 12

DEFAULTS = {
    "obs_host": "localhost",
    "obs_port": 4455,
    "obs_password": "",
    "obs_path": r"C:\Program Files\obs-studio\bin\64bit\obs64.exe",
    "launch_obs": True,              # open OBS (minimised to the tray) if it is not running
    "detect": "any",                 # "any": any app using the microphone | "known": only known call apps
    "poll_interval_sec": 2,
    "start_debounce_sec": 4,         # the microphone must be in use this long before recording starts
    "stop_debounce_sec": 90,         # ...and free this long before recording stops
    "max_recording_min": 240,        # safety stop for a stuck "microphone in use" flag
    # Apps that hold the microphone without being a meeting (matched as lower-case text inside the app id).
    "ignore_apps": [
        "obs64", "obs-studio", "opsmeet", "voiceaccess", "soundrecorder", "audiodg", "textinputhost",
        "speechruntime", "searchhost", "searchapp", "cortana", "narrator",
    ],
    "extra_ignore_apps": [],
    "extra_call_hints": {},          # "known" mode only, e.g. {"gotomeeting": "GoToMeeting"}
}
DEFAULTS.update(uploader.DEFAULTS)   # upload_url, upload_key, upload_min_age_sec, keep_uploaded_days ...

# "known" mode: same rules as the OPS Meet Agent
CALL_PROCESS_HINTS = {
    "teams": "Teams", "ms-teams": "Teams", "zoom": "Zoom", "whatsapp": "WhatsApp",
    "bitrix": "Bitrix24", "slack": "Slack", "discord": "Discord", "webex": "Webex",
}
BROWSER_PROCESSES = ("chrome", "msedge", "firefox", "brave")
BROWSER_TITLE_RULES = [
    (re.compile(r"meet - |google meet"), "Google Meet"),
    (re.compile(r"zoom"), "Zoom"),
    (re.compile(r"microsoft teams"), "Teams"),
    (re.compile(r"whatsapp"), "WhatsApp"),
    (re.compile(r"bitrix"), "Bitrix24"),
]


# ----------------------------------------------------------------------------- settings
PORTABLE_WS_PORT = 4466   # the portable OBS listens here, so it never clashes with an installed OBS on 4455


def read_json(path: Path) -> Optional[dict]:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _version_key(path: Path) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", path.name)) or (0,)


def find_obs_dir(root: Path) -> Optional[Path]:
    """The portable OBS folder next to AutoRecord (OBS-Studio-<version>): the newest one that has obs64.exe."""
    found = [p for p in Path(root).glob("OBS-Studio*") if (p / "bin" / "64bit" / "obs64.exe").is_file()]
    return max(found, key=_version_key) if found else None


def obs_config_dir(obs_dir: Path) -> Path:
    return Path(obs_dir) / "config" / "obs-studio"   # portable mode keeps all OBS settings inside its own folder


def websocket_config_path(obs_dir: Path) -> Path:
    return obs_config_dir(obs_dir) / "plugin_config" / "obs-websocket" / "config.json"


def read_obs_websocket(obs_dir: Path) -> dict:
    """What the portable OBS itself says about its WebSocket server, so the password is never copied anywhere else."""
    data = read_json(websocket_config_path(obs_dir)) or {}
    out = {"enabled": bool(data.get("server_enabled", False))}
    if data.get("server_port"):
        out["port"] = int(data["server_port"])
    if data.get("auth_required", True):
        out["password"] = str(data.get("server_password") or "")
    else:
        out["password"] = ""
    return out


def load_config(base_dir: Path, path: Optional[str] = None, env: Optional[dict] = None) -> dict:
    cfg = dict(DEFAULTS)
    obs_dir = find_obs_dir(Path(base_dir).parent)
    if obs_dir:
        ws = read_obs_websocket(obs_dir)
        cfg.update(obs_dir=str(obs_dir), obs_path=str(obs_dir / "bin" / "64bit" / "obs64.exe"),
                   obs_port=ws.get("port", PORTABLE_WS_PORT), obs_password=ws.get("password", ""),
                   ws_enabled=ws["enabled"])
    own = read_json(Path(path) if path else Path(base_dir) / "obs_autorecord.json")
    if own:
        cfg.update(own)
    env_password = (env if env is not None else os.environ).get("OBS_WS_PASSWORD")
    if env_password:
        cfg["obs_password"] = env_password
    cfg["obs_port"] = int(cfg["obs_port"])
    return cfg


# ----------------------------------------------------------------------------- detection (Windows)
def is_stale_mic_use(start_filetime: int, now_epoch: float, hours: float = STALE_MIC_HOURS) -> bool:
    """A crashed app can leave 'microphone in use' set forever; ignore uses that began long ago."""
    if not start_filetime:
        return False
    return now_epoch - (start_filetime / 10_000_000 - 11644473600) > hours * 3600


def apps_using_microphone_registry() -> list[str]:
    """Ids of apps that currently hold the microphone (Windows privacy ConsentStore).

    Some PCs never fill this registry key (policy or edition), so it is only one of two sources."""
    active: list[str] = []
    now = time.time()

    def scan(path: str):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, path) as key:
                idx = 0
                while True:
                    try:
                        name = winreg.EnumKey(key, idx)
                        idx += 1
                    except OSError:
                        break
                    if name == "NonPackaged":
                        scan(f"{path}\\NonPackaged")
                        continue
                    try:
                        with winreg.OpenKey(key, name) as app_key:
                            stop, _ = winreg.QueryValueEx(app_key, "LastUsedTimeStop")
                            if stop != 0:
                                continue
                            try:
                                start, _ = winreg.QueryValueEx(app_key, "LastUsedTimeStart")
                            except OSError:
                                start = 0
                            if is_stale_mic_use(start, now):
                                continue
                            active.append(name.lower())
                    except OSError:
                        continue
        except OSError:
            pass

    scan(MIC_KEY)
    return active


def _process_image(pid: int) -> str:
    """Full path of a running process, '' if it cannot be read."""
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.windll.kernel32
    kernel32.OpenProcess.restype = wintypes.HANDLE
    handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        size = wintypes.DWORD(1024)
        buf = ctypes.create_unicode_buffer(1024)
        if kernel32.QueryFullProcessImageNameW(handle, 0, buf, ctypes.byref(size)):
            return buf.value
        return ""
    finally:
        kernel32.CloseHandle(handle)


_session_problem_logged: set = set()


def apps_using_microphone_sessions(image_of: Callable[[int], str] = _process_image) -> list[str]:
    """Apps with an ACTIVE capture stream on any microphone (Windows Core Audio sessions).

    Uses winaudio.py (ctypes, no extra packages). Returns ids in the same 'c:#path#app.exe' form as the registry source."""
    import winaudio

    active: list[str] = []
    for pid in winaudio.active_capture_pids():
        try:
            image = image_of(pid)
        except Exception as exc:
            log.debug("audio session pid %s skipped: %s", pid, exc)
            continue
        if image:
            active.append(image.replace("\\", "#").lower())
    return active


def apps_using_microphone() -> list[str]:
    """Apps using the microphone right now, from the privacy registry and from live audio sessions."""
    found: list[str] = []
    for source in (apps_using_microphone_registry, apps_using_microphone_sessions):
        try:
            found.extend(source())
        except Exception as exc:  # a COM hiccup must not stop the other source
            key = (source.__name__, type(exc).__name__, str(exc))
            if key not in _session_problem_logged:
                _session_problem_logged.add(key)
                log.warning("%s unavailable: %s", source.__name__, exc)
    return list(dict.fromkeys(found))


def get_visible_window_titles() -> list[str]:
    import ctypes

    titles: list[str] = []
    user32 = ctypes.windll.user32
    enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.c_void_p, ctypes.c_void_p)

    def callback(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            length = user32.GetWindowTextLengthW(hwnd)
            if length > 0:
                buf = ctypes.create_unicode_buffer(length + 1)
                user32.GetWindowTextW(hwnd, buf, length + 1)
                titles.append(buf.value)
        return True

    user32.EnumWindows(enum_proc(callback), 0)
    return titles


def app_label(app_id: str) -> str:
    """'c:#program files#zoom#bin#zoom.exe' -> 'zoom';  'msteams_8wekyb3d8bbwe' -> 'msteams'."""
    name = app_id.replace("#", "\\").rsplit("\\", 1)[-1]
    name = re.sub(r"\.exe$", "", name, flags=re.I)
    return name.split("_", 1)[0] or app_id


def classify_known(active_apps: list[str], titles: list[str], extra_hints: Optional[dict] = None) -> Optional[str]:
    hints = dict(CALL_PROCESS_HINTS)
    hints.update({k.lower(): v for k, v in (extra_hints or {}).items()})
    for app_id in active_apps:
        for hint, label in hints.items():
            if hint in app_id:
                return label
    if any(b in a for a in active_apps for b in BROWSER_PROCESSES):
        for title in (t.lower() for t in titles):
            for rx, label in BROWSER_TITLE_RULES:
                if rx.search(title):
                    return label
    return None


def make_detector(cfg: dict, mic_fn: Callable[[], list[str]] = apps_using_microphone,
                  titles_fn: Callable[[], list[str]] = get_visible_window_titles) -> Callable[[], Optional[str]]:
    ignore = [str(x).lower() for x in list(cfg.get("ignore_apps", [])) + list(cfg.get("extra_ignore_apps", []))]
    known_only = str(cfg.get("detect", "any")).lower() == "known"

    def detect() -> Optional[str]:
        apps = [a for a in mic_fn() if not any(i in a for i in ignore)]
        if not apps:
            return None
        if known_only:
            return classify_known(apps, titles_fn(), cfg.get("extra_call_hints"))
        return app_label(apps[0])

    return detect


# ----------------------------------------------------------------------------- OBS
def obs_client_factory(cfg: dict):
    return obsws_lite.ReqClient(host=cfg["obs_host"], port=int(cfg["obs_port"]), password=cfg["obs_password"], timeout=3)


def obs_is_recording(cfg: dict) -> bool:
    """Ask OBS whether it is recording right now (False if OBS cannot be reached)."""
    try:
        return bool(obs_client_factory(cfg).get_record_status().output_active)
    except Exception:
        return False


def _no_window() -> dict:
    return {"creationflags": 0x08000000} if os.name == "nt" else {}  # CREATE_NO_WINDOW


def _win_path_key(path: str) -> str:
    """Windows paths are case-insensitive and may use / or \\: compare them in one form."""
    return str(path).replace("/", "\\").rstrip("\\").lower()


def is_process_running(image_name: str, full_path: Optional[str] = None) -> bool:
    """True if image_name is running. With full_path only that exact program counts (another OBS install does not)."""
    try:
        out = subprocess.run(["tasklist", "/FI", f"IMAGENAME eq {image_name}", "/FO", "CSV", "/NH"], capture_output=True,
                             text=True, timeout=10, **_no_window()).stdout
    except Exception:
        return False
    pids = [int(row[1]) for row in csv.reader(out.splitlines())
            if len(row) >= 2 and row[0].lower() == image_name.lower() and row[1].isdigit()]
    if not pids:
        return False
    if not full_path:
        return True
    want = _win_path_key(full_path)
    for pid in pids:
        image = _process_image(pid)
        if not image or _win_path_key(image) == want:
            return True   # the same program, or it cannot be told apart: do not start a second copy
    return False


def launch_obs(path: str) -> bool:
    """Open the portable OBS minimised to the tray. Does nothing if it is already open (a second copy shows an error box)."""
    p = Path(path)
    if not p.exists():
        log.warning("OBS not found at %s (set obs_path in obs_autorecord.json)", p)
        return False
    if is_process_running(p.name, str(p)):
        return False
    sentinel = obs_config_dir(p.parent.parent.parent) / ".sentinel"
    if sentinel.exists():
        shutil.rmtree(sentinel, ignore_errors=True)
    kw = {"creationflags": 0x00000008 | 0x00000200} if os.name == "nt" else {}  # DETACHED_PROCESS | NEW_PROCESS_GROUP
    subprocess.Popen([str(p), "--minimize-to-tray", "--disable-shutdown-check"], cwd=str(p.parent), **kw)
    log.info("Started OBS (minimised to the tray)")
    return True


class AutoRecorder:
    """Decides when to start/stop OBS. All timing uses the injected clock so it can be tested."""

    def __init__(self, cfg: dict, detect: Callable[[], Optional[str]], obs_factory: Callable[[dict], object],
                 launcher: Optional[Callable[[], bool]] = None, clock: Callable[[], float] = time.monotonic):
        self.cfg = cfg
        self.detect = detect
        self.obs_factory = obs_factory
        self.launcher = launcher
        self.clock = clock
        self.client = None
        self.recording = False          # we started OBS and have not stopped it yet
        self.attempted = False          # one start attempt per meeting: never fight a manual stop
        self.cont_since: Optional[float] = None   # microphone continuously in use since...
        self.last_seen: Optional[float] = None    # ...last tick it was in use
        self.label: Optional[str] = None
        self.rec_started = 0.0
        self.next_try = 0.0
        self.next_launch = 0.0
        self.stop_failures = 0
        self._last_warn: dict[str, float] = {}

    @property
    def busy(self) -> bool:
        """True while a meeting is going on (microphone in use, or still within the stop delay) or we are recording."""
        return self.recording or self.last_seen is not None or self.cont_since is not None

    # -- helpers
    def _warn(self, key: str, text: str, every: float = 60.0) -> None:
        now = self.clock()
        if now - self._last_warn.get(key, -1e9) >= every:
            self._last_warn[key] = now
            log.warning(text)

    def _connect(self):
        if self.client is None:
            self.client = self.obs_factory(self.cfg)
        return self.client

    def _drop(self) -> None:
        self.client = None

    def ensure_obs_open(self) -> None:
        now = self.clock()
        if self.launcher and self.cfg.get("launch_obs") and now >= self.next_launch:
            self.next_launch = now + 90
            try:
                self.launcher()
            except Exception as exc:
                self._warn("launch", f"Could not start OBS ({exc})")

    # -- actions
    def _start(self) -> None:
        now = self.clock()
        if now < self.next_try:
            return
        self.next_try = now + 5
        try:
            client = self._connect()
            if client.get_record_status().output_active:
                log.info("OBS is already recording; leaving it alone")
                self.attempted = True
                return
            client.start_record()
        except Exception as exc:
            self._drop()
            self._warn("start", f"Cannot start OBS recording yet ({exc}); will retry")
            self.ensure_obs_open()
            return
        self.recording = True
        self.attempted = True
        self.rec_started = now
        self.stop_failures = 0
        log.info("Recording started (%s)", self.label)

    def _stop(self, reason: str) -> None:
        try:
            client = self._connect()
            if not client.get_record_status().output_active:
                log.info("OBS was already stopped (%s)", reason)
                self.recording = False
                return
            resp = client.stop_record()
            log.info("Recording stopped (%s): %s", reason, getattr(resp, "output_path", None) or "saved by OBS")
            self.recording = False
        except Exception as exc:
            self._drop()
            self.stop_failures += 1
            if self.stop_failures >= 3:
                log.error("Giving up stopping OBS after %d tries (%s). Stop it by hand if it is still recording.",
                          self.stop_failures, exc)
                self.recording = False
            else:
                self._warn("stop", f"Cannot stop OBS recording yet ({exc}); will retry", every=0)

    # -- main step
    def tick(self) -> None:
        now = self.clock()
        try:
            label = self.detect()
        except Exception:
            log.exception("Detection failed; skipping this check")
            return

        if label:
            if self.cont_since is None:
                self.cont_since = now
                log.info("Microphone in use by %s", label)
            self.last_seen = now
            self.label = label
        else:
            self.cont_since = None

        gone = (not label) and self.last_seen is not None and now - self.last_seen >= self.cfg["stop_debounce_sec"]

        if self.recording and (gone or now - self.rec_started >= self.cfg["max_recording_min"] * 60):
            self._stop("meeting ended" if gone else "maximum length reached")
        if gone and not self.recording:
            self.attempted = False
            self.last_seen = None
            self.stop_failures = 0
        if (label and not self.recording and not self.attempted and self.cont_since is not None
                and now - self.cont_since >= self.cfg["start_debounce_sec"]):
            self._start()

    def run(self, sleep: Callable[[float], None] = time.sleep) -> None:
        if self.launcher and self.cfg.get("launch_obs"):
            self.ensure_obs_open()
        try:
            while True:
                self.tick()
                sleep(float(self.cfg["poll_interval_sec"]))
        finally:
            if self.recording:
                self._stop("exiting")


# ----------------------------------------------------------------------------- command line
def setup_logging(console: bool) -> Path:
    home = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "OBSAutoRecord"
    home.mkdir(parents=True, exist_ok=True)
    log.setLevel(logging.INFO)
    for old in [h for h in log.handlers if isinstance(h, (logging.handlers.RotatingFileHandler, logging.StreamHandler))
                and not type(h).__name__.startswith("_")]:   # reloading inside OBS must not stack duplicate handlers
        log.removeHandler(old)
        old.close()
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s")
    fh = logging.handlers.RotatingFileHandler(home / "obs_autorecord.log", maxBytes=1_000_000, backupCount=3, encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)
    if console and sys.stdout is not None:
        sh = logging.StreamHandler(sys.stdout)
        sh.setFormatter(fmt)
        log.addHandler(sh)
    return home


_mutex_handle = None


def already_running() -> bool:
    global _mutex_handle
    import ctypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    _mutex_handle = kernel32.CreateMutexW(None, False, "Local\\OBSAutoRecordSingleInstance")  # kept open until exit
    return ctypes.get_last_error() == 183  # ERROR_ALREADY_EXISTS


def set_ini_value(text: str, section: str, key: str, value: str) -> str:
    """Set key=value inside [section] of an OBS .ini text and keep the file's line endings. Adds it if missing."""
    nl = "\r\n" if "\r\n" in text else "\n"
    lines = text.split(nl)
    start = next((i for i, ln in enumerate(lines) if ln.strip() == f"[{section}]"), None)
    if start is None:
        while lines and lines[-1] == "":
            lines.pop()
        return nl.join(lines + ["", f"[{section}]", f"{key}={value}", ""])
    end = next((i for i in range(start + 1, len(lines)) if lines[i].startswith("[")), len(lines))
    for i in range(start + 1, end):
        if "=" in lines[i] and lines[i].split("=", 1)[0].strip() == key:
            lines[i] = f"{key}={value}"
            return nl.join(lines)
    at = end
    while at > start + 1 and lines[at - 1].strip() == "":
        at -= 1
    lines.insert(at, f"{key}={value}")
    return nl.join(lines)


def _ini_path(path: str) -> str:
    return str(path).replace("\\", "\\\\")   # OBS writes backslashes doubled in its .ini files


def _write_text_keep_bom(path: Path, text: str) -> None:
    with open(path, "w", encoding="utf-8-sig", newline="") as fh:
        fh.write(text)


def cmd_setup(cfg: dict, recordings_dir: Optional[str] = None) -> int:
    """One-time setup of the portable OBS: WebSocket server on (with a password OBS made itself) and a Recordings folder."""
    if not cfg.get("obs_dir"):
        print("Portable OBS not found. Keep the AutoRecord folder next to the OBS-Studio-<version> folder.")
        return 1
    obs_dir = Path(cfg["obs_dir"])
    if is_process_running("obs64.exe", cfg.get("obs_path")):
        print("Close this OBS first (it rewrites its settings when it closes), then run setup again.")
        return 1

    ws_path = websocket_config_path(obs_dir)
    ws = read_json(ws_path) or {}
    ws.update(server_enabled=True, auth_required=True, first_load=False, alerts_enabled=False)
    if int(ws.get("server_port") or 4455) == 4455:
        ws["server_port"] = PORTABLE_WS_PORT
    if not ws.get("server_password"):
        ws["server_password"] = secrets.token_urlsafe(16)
    ws_path.parent.mkdir(parents=True, exist_ok=True)
    ws_path.write_text(json.dumps(ws, indent=2) + "\n", encoding="utf-8")
    print(f"WebSocket server: on, port {ws['server_port']}, password set (kept inside OBS's own settings)")

    folder = recordings_dir or str(obs_dir.parent / "Recordings")
    if os.name == "nt" or recordings_dir is None:
        Path(folder).mkdir(parents=True, exist_ok=True)
    profiles = sorted((obs_config_dir(obs_dir) / "basic" / "profiles").glob("*/basic.ini"))
    for ini in profiles:
        with open(ini, encoding="utf-8-sig", newline="") as fh:
            text = fh.read()
        text = set_ini_value(text, "SimpleOutput", "FilePath", _ini_path(folder))
        if "[AdvOut]" in text:
            text = set_ini_value(text, "AdvOut", "RecFilePath", _ini_path(folder))
        _write_text_keep_bom(ini, text)
    print(f"Recordings folder: {folder}" + ("" if profiles else "  (OBS has not made a profile yet; run setup again after its first start)"))
    return 0


def cmd_check(cfg: dict) -> int:
    print(f"OBS Auto Record {__version__}")
    print(f"OBS program: {cfg['obs_path']}  ({'portable copy found' if cfg.get('obs_dir') else 'portable copy NOT found'})")
    if cfg.get("obs_dir") and not cfg.get("ws_enabled"):
        print("  The WebSocket server is off in this OBS: run  python obs_autorecord.py --setup  (with OBS closed).")
    print(f"OBS WebSocket: {cfg['obs_host']}:{cfg['obs_port']}  (password {'set' if cfg['obs_password'] else 'EMPTY'})")
    code = 0
    try:
        client = obs_client_factory(cfg)
        version = client.get_version()
        print(f"  connected: OBS {getattr(version, 'obs_version', '?')}, WebSocket {getattr(version, 'obs_web_socket_version', '?')}")
        print(f"  recording now: {client.get_record_status().output_active}")
    except Exception as exc:
        code = 1
        print(f"  NOT connected: {exc}")
        print("  Check: OBS is open (it is started for you), and --setup has been run once.")
    try:
        for name, source in (("registry", apps_using_microphone_registry), ("audio sessions", apps_using_microphone_sessions)):
            try:
                print(f"Microphone users ({name}): {source() or 'none'}")
            except Exception as exc:
                print(f"Microphone users ({name}): NOT AVAILABLE - {type(exc).__name__}: {exc}")
        raw = apps_using_microphone()
        print(f"Apps using the microphone: {raw or 'none'}")
        label = make_detector(cfg)()
        print(f"Detected meeting ({cfg['detect']} mode): {label or 'none'}")
    except Exception as exc:
        code = 1
        print(f"Detection failed: {exc}")
    print("Upload to the server:")
    if not uploader.enabled(cfg):
        print("  OFF (upload_url and upload_key are not set in obs_autorecord.json)")
    else:
        ok, message = uploader.check_server(cfg)
        print(f"  {cfg['upload_url']}: {message}")
        if not ok:
            code = 1
        up = uploader.Uploader(cfg, Path(__file__).resolve().parent)
        waiting, megabytes = up.status()
        print(f"  Recordings folder: {up.dir}  ({waiting} file(s), {megabytes:.0f} MB not sent yet)")
    return code


def cmd_upload_now(cfg: dict, base_dir: Path) -> int:
    """Send what is waiting right now (for testing, or to catch up) and say what happened."""
    setup_logging(console=True)
    if not uploader.enabled(cfg):
        print("Uploading is off: set upload_url and upload_key in obs_autorecord.json")
        return 1
    up = uploader.Uploader(cfg, base_dir, obs_recording=lambda: obs_is_recording(cfg))
    result = up.run_once()
    print(f"Recordings folder {up.dir}: sent {result['uploaded']}, failed {result['failed']}, waiting {result['waiting']}")
    return 1 if result["failed"] else 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="Start and stop OBS recording automatically when a meeting is detected.")
    parser.add_argument("--setup", action="store_true", help="one-time: enable OBS's WebSocket server and set the Recordings folder (OBS closed)")
    parser.add_argument("--recordings-dir", default=None, help="Recordings folder to write into OBS's settings (default: Recordings next to the OBS folder)")
    parser.add_argument("--check", action="store_true", help="test the OBS connection and show what is detected")
    parser.add_argument("--config", default=None, help="path to a settings file (default: obs_autorecord.json next to this script)")
    parser.add_argument("--upload-now", action="store_true", help="send the finished recordings that are waiting to the server, then exit")
    parser.add_argument("--known-only", action="store_true", help="only Teams, Zoom, Meet, WhatsApp, Slack, Discord, Webex, Bitrix24")
    parser.add_argument("--version", action="store_true")
    args = parser.parse_args(argv)
    if args.version:
        print(__version__)
        return 0
    base_dir = Path(__file__).resolve().parent
    cfg = load_config(base_dir, args.config)
    if args.setup:
        return cmd_setup(cfg, args.recordings_dir)
    if args.upload_now:
        return cmd_upload_now(cfg, base_dir)
    if winreg is None:
        print("This tool runs on Windows only.")
        return 2
    if args.known_only:
        cfg["detect"] = "known"
    if args.check:
        setup_logging(console=False)
        return cmd_check(cfg)
    setup_logging(console=True)
    if already_running():
        log.info("Already running; exiting.")
        return 0
    log.info("OBS Auto Record %s started (%s mode, OBS at %s:%s)", __version__, cfg["detect"], cfg["obs_host"], cfg["obs_port"])
    rec = AutoRecorder(cfg, make_detector(cfg), obs_client_factory, launcher=lambda: launch_obs(cfg["obs_path"]))
    up = None
    if uploader.enabled(cfg):
        up = uploader.Uploader(cfg, base_dir, busy=lambda: rec.busy, obs_recording=lambda: obs_is_recording(cfg))
        threading.Thread(target=up.run_forever, name="uploader", daemon=True).start()
        log.info("Recordings in %s are sent to %s after each meeting", up.dir, cfg["upload_url"])
    else:
        log.info("Uploading is off: set upload_url and upload_key in obs_autorecord.json to send recordings to the server")
    try:
        rec.run()
    except KeyboardInterrupt:
        pass
    finally:
        if up:
            up.stop.set()
    return 0


if __name__ == "__main__":
    sys.exit(main())
