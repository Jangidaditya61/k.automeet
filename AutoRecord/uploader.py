"""Sends finished OBS recordings to the central meeting server. Standard library only.

It runs as a background thread inside obs_autorecord.py. A recording is sent when
  - no meeting is in progress and OBS is not recording (an upload never competes with a call), and
  - the file has not changed for upload_min_age_sec.
Sent files move into the 'uploaded' folder inside Recordings and are deleted after keep_uploaded_days days.
A file that fails stays where it is and is tried again with a growing pause (1, 2, 4 ... up to 30 minutes),
also after the PC restarts, so nothing is lost when the server or the network is down.
"""
from __future__ import annotations

import configparser
import getpass
import hashlib
import http.client
import json
import logging
import os
import select
import socket
import ssl
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import quote, urlsplit

log = logging.getLogger("obs-autorecord.upload")

VIDEO_EXT = (".mp4", ".mkv", ".mov", ".flv", ".ts", ".m4v")
CHUNK = 256 * 1024
MAX_PAUSE_SEC = 1800

DEFAULTS = {
    "upload_url": "",                # e.g. http://10.0.8.36:8470/upload  (empty = uploading is off)
    "upload_key": "",                # the shared key the server was started with
    "upload_insecure_tls": False,    # https with a self-signed certificate: set true to skip the certificate check
    "upload_min_age_sec": 60,        # a file must be unchanged this long before it is sent
    "upload_poll_sec": 30,           # how often to look for files to send
    "upload_limit_kbps": 0,          # 0 = no limit
    "keep_uploaded_days": 3,         # days to keep the local copy after it was sent; 0 = delete at once, -1 = keep forever
    "recordings_dir": "",            # empty = the folder OBS records into
}


class UploadAborted(Exception):
    """A meeting started while a file was being sent; the file is sent later."""


class UploadRejected(Exception):
    def __init__(self, status: int, text: str = ""):
        super().__init__(f"server answered {status}" + (f": {text}" if text else ""))
        self.status = status


def enabled(cfg: dict) -> bool:
    return bool(str(cfg.get("upload_url") or "").strip() and str(cfg.get("upload_key") or "").strip())


# ----------------------------------------------------------------------------- where OBS records
def _ini(path: Path) -> Optional[configparser.ConfigParser]:
    cp = configparser.ConfigParser(interpolation=None, strict=False)
    try:
        cp.read_string(Path(path).read_text(encoding="utf-8-sig"))
    except (OSError, configparser.Error):
        return None
    return cp


def _unescape(value: str) -> str:
    return value.strip().replace("\\\\", "\\")   # OBS writes backslashes doubled in its .ini files


def recordings_dir_from_obs(obs_dir: Path) -> Optional[Path]:
    """The folder the active OBS profile records into (None if OBS has no profile yet)."""
    conf = Path(obs_dir) / "config" / "obs-studio"
    profiles = conf / "basic" / "profiles"
    user = _ini(conf / "user.ini")
    names = []
    if user is not None:
        for key in ("profiledir", "profile"):
            if user.has_option("Basic", key):
                names.append(user.get("Basic", key).strip())
    names += [p.parent.name for p in sorted(profiles.glob("*/basic.ini"))]
    for name in names:
        cp = _ini(profiles / name / "basic.ini")
        if cp is None:
            continue
        advanced = cp.has_option("Output", "mode") and cp.get("Output", "mode").strip().lower() == "advanced"
        section, key = ("AdvOut", "recfilepath") if advanced else ("SimpleOutput", "filepath")
        if cp.has_option(section, key) and cp.get(section, key).strip():
            return Path(_unescape(cp.get(section, key)))
    return None


def recordings_dir(cfg: dict, base_dir: Path) -> Path:
    if str(cfg.get("recordings_dir") or "").strip():
        return Path(cfg["recordings_dir"])
    obs_dir = cfg.get("obs_dir")
    if obs_dir:
        return recordings_dir_from_obs(Path(obs_dir)) or Path(obs_dir).parent / "Recordings"
    return Path(base_dir).parent / "Recordings"


# ----------------------------------------------------------------------------- one upload
def sha256_file(path: Path, should_abort: Optional[Callable[[], bool]] = None) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            if should_abort and should_abort():
                raise UploadAborted()
            chunk = fh.read(1 << 20)
            if not chunk:
                return h.hexdigest()
            h.update(chunk)


def identity() -> tuple[str, str]:
    computer = os.environ.get("COMPUTERNAME") or socket.gethostname() or "unknown-pc"
    try:
        user = getpass.getuser()
    except Exception:
        user = os.environ.get("USERNAME") or "unknown"
    return computer, user


def _connect(cfg: dict, parts, timeout: float = 60):
    if parts.scheme == "https":
        ctx = ssl.create_default_context()
        if cfg.get("upload_insecure_tls"):
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return http.client.HTTPSConnection(parts.hostname, parts.port or 443, timeout=timeout, context=ctx)
    return http.client.HTTPConnection(parts.hostname, parts.port or 80, timeout=timeout)


def _target(cfg: dict):
    parts = urlsplit(str(cfg["upload_url"]).strip())
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError(f"upload_url is not a web address: {cfg['upload_url']!r}")
    return parts


def upload_file(cfg: dict, path: Path, should_abort: Optional[Callable[[], bool]] = None,
                sleep: Callable[[float], None] = time.sleep) -> str:
    """Send one file. Returns 'uploaded' or 'exists' (the server already had this exact file). Raises on any failure."""
    path = Path(path)
    parts = _target(cfg)
    stat = path.stat()
    size = stat.st_size
    digest = sha256_file(path, should_abort)
    computer, user = identity()
    headers = {
        "Authorization": "Bearer " + str(cfg["upload_key"]).strip(),
        "Content-Type": "application/octet-stream",
        "Content-Length": str(size),
        "X-Filename": quote(path.name),
        "X-Sha256": digest,
        "X-Computer": quote(computer),
        "X-User": quote(user),
        "X-Recorded-At": datetime.fromtimestamp(stat.st_mtime).isoformat(timespec="seconds"),
        "Expect": "100-continue",
    }
    limit = float(cfg.get("upload_limit_kbps") or 0) * 1000 / 8   # bytes per second, 0 = unlimited
    conn = _connect(cfg, parts)
    resp = None
    try:
        conn.putrequest("POST", (parts.path or "/upload") + (f"?{parts.query}" if parts.query else ""))
        for k, v in headers.items():
            conn.putheader(k, v)
        conn.endheaders()
        skip_body = False
        if conn.sock is not None and select.select([conn.sock], [], [], 2.0)[0]:
            peek = conn.sock.recv(64, socket.MSG_PEEK)
            if peek.startswith(b"HTTP/") and not peek.startswith((b"HTTP/1.1 100", b"HTTP/1.0 100")):
                skip_body = True
            elif peek.startswith((b"HTTP/1.1 100", b"HTTP/1.0 100")):
                buf = b""
                while b"\r\n\r\n" not in buf and len(buf) < 4096:
                    b1 = conn.sock.recv(1)
                    if not b1:
                        break
                    buf += b1
        sent = 0
        started = time.monotonic()
        try:
            if not skip_body:
                with open(path, "rb") as fh:
                    while sent < size:
                        if should_abort and should_abort():
                            raise UploadAborted()
                        chunk = fh.read(min(CHUNK, size - sent))
                        if not chunk:
                            raise OSError("the file got shorter while it was being sent")
                        conn.send(chunk)
                        sent += len(chunk)
                        if limit:
                            pause = sent / limit - (time.monotonic() - started)
                            if pause > 0:
                                sleep(pause)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            try:   # the server may have answered early (for example 401) and hung up: show its answer, not the broken pipe
                resp = conn.getresponse()
            except Exception:
                raise
        if resp is None:
            resp = conn.getresponse()
        text = resp.read(4096).decode("utf-8", "replace")
        status = resp.status
    finally:
        conn.close()
    if status in (200, 201):
        return "exists" if status == 200 else "uploaded"
    detail = ""
    try:
        detail = str(json.loads(text).get("error", ""))
    except ValueError:
        detail = text.strip()[:120]
    raise UploadRejected(status, detail)


def check_server(cfg: dict, timeout: float = 10) -> tuple[bool, str]:
    """Ask the server whether it is up and accepts our key."""
    if not enabled(cfg):
        return False, "upload_url / upload_key are not set"
    try:
        parts = _target(cfg)
        base = parts.path[:-len("/upload")] if parts.path.endswith("/upload") else parts.path.rstrip("/")
        conn = _connect(cfg, parts, timeout)
        try:
            conn.request("GET", base + "/health", headers={"Authorization": "Bearer " + str(cfg["upload_key"]).strip()})
            resp = conn.getresponse()
            body = resp.read(4096).decode("utf-8", "replace")
        finally:
            conn.close()
    except Exception as exc:
        return False, f"cannot reach the server: {exc}"
    if resp.status != 200:
        return False, f"server answered {resp.status}"
    try:
        info = json.loads(body)
    except ValueError:
        return False, "the address answered, but not like the meeting receiver"
    if not info.get("authorized"):
        return False, "the server is up but rejected the key (upload_key does not match the server's key)"
    return True, f"server is up, {info.get('free_gb', '?')} GB free"


# ----------------------------------------------------------------------------- the background job
class Uploader:
    """Looks in the Recordings folder and sends what is finished. All clocks are injectable for tests."""

    def __init__(self, cfg: dict, base_dir: Path, busy: Optional[Callable[[], bool]] = None,
                 obs_recording: Optional[Callable[[], bool]] = None, upload: Optional[Callable[..., str]] = None,
                 wall: Callable[[], float] = time.time, mono: Callable[[], float] = time.monotonic):
        self.cfg = cfg
        self.dir = recordings_dir(cfg, Path(base_dir))
        self.busy = busy or (lambda: False)                    # cheap: a meeting is in progress
        self.obs_recording = obs_recording or (lambda: False)  # asks OBS: used once per pass, only when files are waiting
        self.upload = upload or upload_file
        self.wall = wall
        self.mono = mono
        self.retry: dict[str, tuple[int, float]] = {}
        self.stop = threading.Event()

    def pending(self) -> list[Path]:
        cutoff = self.wall() - float(self.cfg.get("upload_min_age_sec", 60))
        found: list[tuple[float, Path]] = []
        try:
            entries = list(self.dir.iterdir())
        except OSError:
            return []
        for p in entries:
            try:
                if p.name.startswith(".") or p.suffix.lower() not in VIDEO_EXT or not p.is_file():
                    continue
                st = p.stat()
            except OSError:
                continue
            if st.st_size > 0 and st.st_mtime <= cutoff:
                found.append((st.st_mtime, p))
        return [p for _, p in sorted(found)]

    def run_once(self) -> dict:
        result = {"uploaded": 0, "failed": 0, "waiting": 0}
        if not enabled(self.cfg):
            return result
        files = self.pending()
        if files and (self.busy() or self.obs_recording()):
            result["waiting"] = len(files)
            files = []
        for p in files:
            failures, not_before = self.retry.get(p.name, (0, 0.0))
            if self.mono() < not_before:
                result["waiting"] += 1
                continue
            if self.busy():
                result["waiting"] += 1
                break
            try:
                outcome = self.upload(self.cfg, p, should_abort=self.busy)
            except UploadAborted:
                log.info("Sending %s paused: a meeting started. It will be sent afterwards.", p.name)
                result["waiting"] += 1
                break
            except Exception as exc:
                failures += 1
                pause = min(60 * 2 ** (failures - 1), MAX_PAUSE_SEC)
                self.retry[p.name] = (failures, self.mono() + pause)
                result["failed"] += 1
                log.warning("Could not send %s (%s). Next try in %d min.", p.name, exc, max(1, pause // 60))
                if not isinstance(exc, UploadRejected) and isinstance(exc, (OSError, http.client.HTTPException)):
                    break   # the server cannot be reached: do not try every other file now
                continue
            self.retry.pop(p.name, None)
            self._finish(p, outcome)
            result["uploaded"] += 1
        self.purge()
        return result

    def _finish(self, p: Path, outcome: str) -> None:
        keep_days = float(self.cfg.get("keep_uploaded_days", 3))
        size_mb = 0.0
        try:
            size_mb = p.stat().st_size / 1e6
            if keep_days == 0:
                p.unlink()
            else:
                folder = self.dir / "uploaded"
                folder.mkdir(exist_ok=True)
                dest = folder / p.name
                if dest.exists():
                    dest = folder / f"{p.stem}-{int(self.wall())}{p.suffix}"
                os.replace(p, dest)
                os.utime(dest, None)   # the keep-days clock starts when it was sent
        except OSError as exc:
            log.warning("Sent %s but could not move it away (%s); the server ignores a second copy.", p.name, exc)
        log.info("Sent %s (%.1f MB): %s", p.name, size_mb, "server already had it" if outcome == "exists" else "stored on the server")

    def purge(self) -> None:
        keep_days = float(self.cfg.get("keep_uploaded_days", 3))
        if keep_days < 0:
            return
        folder = self.dir / "uploaded"
        try:
            items = list(folder.iterdir())
        except OSError:
            return
        limit = self.wall() - keep_days * 86400
        for p in items:
            try:
                if p.is_file() and p.stat().st_mtime < limit:
                    p.unlink()
                    log.info("Deleted the old local copy %s", p.name)
            except OSError:
                pass

    def status(self) -> tuple[int, float]:
        """(files waiting to be sent, their size in MB) - includes files that are still too fresh."""
        n, total = 0, 0.0
        try:
            for p in self.dir.iterdir():
                if p.is_file() and p.suffix.lower() in VIDEO_EXT and not p.name.startswith("."):
                    n += 1
                    total += p.stat().st_size / 1e6
        except OSError:
            pass
        return n, total

    def run_forever(self) -> None:
        while True:
            try:
                self.run_once()
            except Exception:
                log.exception("Upload pass failed; will try again")
            if self.stop.wait(float(self.cfg.get("upload_poll_sec", 30))):
                return
