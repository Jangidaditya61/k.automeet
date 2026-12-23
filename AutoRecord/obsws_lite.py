"""Minimal OBS WebSocket v5 client. Standard library only (replaces obsws-python + websocket-client).

Only what Auto Record needs: connect (with the password), GetVersion, GetRecordStatus, StartRecord, StopRecord.
Protocol: https://github.com/obsproject/obs-websocket/blob/master/docs/generated/protocol.md
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import struct
import threading
import types
import uuid

_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"


class OBSError(Exception):
    pass


class _WebSocket:
    """Just enough RFC 6455 for a local text-message client."""

    def __init__(self, host: str, port: int, timeout: float):
        self.sock = socket.create_connection((host, port), timeout=timeout)
        self.sock.settimeout(timeout)
        key = base64.b64encode(os.urandom(16)).decode()
        self.sock.sendall((f"GET / HTTP/1.1\r\nHost: {host}:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
                           f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\n"
                           f"Sec-WebSocket-Protocol: obswebsocket.json\r\n\r\n").encode())
        head = b""
        while b"\r\n\r\n" not in head:
            chunk = self.sock.recv(1024)
            if not chunk:
                raise OBSError("OBS closed the connection during the handshake")
            head += chunk
            if len(head) > 16384:
                raise OBSError("unexpected answer from the OBS WebSocket port")
        head, _, self._buf = head.partition(b"\r\n\r\n")
        lines = head.decode("latin-1").split("\r\n")
        if " 101 " not in lines[0] + " ":
            raise OBSError(f"not an OBS WebSocket server: {lines[0]}")
        accept = base64.b64encode(hashlib.sha1((key + _GUID).encode()).digest()).decode()
        headers = {k.strip().lower(): v.strip() for k, _, v in (ln.partition(":") for ln in lines[1:])}
        if headers.get("sec-websocket-accept") != accept:
            raise OBSError("the WebSocket handshake answer was wrong")

    def _read(self, n: int) -> bytes:
        while len(self._buf) < n:
            chunk = self.sock.recv(65536)
            if not chunk:
                raise OBSError("OBS closed the connection")
            self._buf += chunk
        data, self._buf = self._buf[:n], self._buf[n:]
        return data

    def send(self, opcode: int, payload: bytes) -> None:
        mask = os.urandom(4)
        n = len(payload)
        head = bytes([0x80 | opcode])
        if n < 126:
            head += bytes([0x80 | n])
        elif n < 65536:
            head += bytes([0x80 | 126]) + struct.pack(">H", n)
        else:
            head += bytes([0x80 | 127]) + struct.pack(">Q", n)
        masked = bytes(b ^ mask[i % 4] for i, b in enumerate(payload))
        self.sock.sendall(head + mask + masked)

    def recv_text(self) -> str:
        message = b""
        while True:
            b1, b2 = self._read(2)
            fin, opcode, n = b1 & 0x80, b1 & 0x0F, b2 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            mask = self._read(4) if b2 & 0x80 else None
            data = self._read(n)
            if mask:
                data = bytes(b ^ mask[i % 4] for i, b in enumerate(data))
            if opcode == 0x9:        # ping -> pong
                self.send(0xA, data)
            elif opcode == 0x8:      # close
                raise OBSError("OBS closed the connection")
            elif opcode in (0x0, 0x1, 0x2):
                message += data
                if fin:
                    return message.decode("utf-8")

    def close(self) -> None:
        try:
            self.send(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass


def _auth_string(password: str, salt: str, challenge: str) -> str:
    secret = base64.b64encode(hashlib.sha256((password + salt).encode()).digest()).decode()
    return base64.b64encode(hashlib.sha256((secret + challenge).encode()).digest()).decode()


class ReqClient:
    """Same calls as obsws_python.ReqClient that obs_autorecord.py uses."""

    def __init__(self, host: str = "localhost", port: int = 4455, password: str = "", timeout: float = 3):
        self._lock = threading.Lock()
        self._ws = _WebSocket(host, int(port), timeout)
        try:
            hello = json.loads(self._ws.recv_text())
            if hello.get("op") != 0:
                raise OBSError("OBS did not send a Hello message")
            identify = {"rpcVersion": 1, "eventSubscriptions": 0}
            auth = hello["d"].get("authentication")
            if auth:
                if not password:
                    raise OBSError("OBS WebSocket needs a password and none is set")
                identify["authentication"] = _auth_string(password, auth["salt"], auth["challenge"])
            self._ws.send(0x1, json.dumps({"op": 1, "d": identify}).encode())
            reply = json.loads(self._ws.recv_text())   # a wrong password makes OBS close: recv_text raises OBSError
            if reply.get("op") != 2:
                raise OBSError("OBS did not accept the login")
            self.version = hello["d"]
        except Exception:
            self._ws.close()
            raise

    def _request(self, request_type: str, data: dict | None = None) -> dict:
        request_id = str(uuid.uuid4())
        body = {"requestType": request_type, "requestId": request_id}
        if data:
            body["requestData"] = data
        with self._lock:
            self._ws.send(0x1, json.dumps({"op": 6, "d": body}).encode())
            while True:
                msg = json.loads(self._ws.recv_text())
                if msg.get("op") == 7 and msg["d"].get("requestId") == request_id:
                    break
        status = msg["d"].get("requestStatus", {})
        if not status.get("result"):
            raise OBSError(f"{request_type} failed ({status.get('code')}): {status.get('comment', '')}")
        return msg["d"].get("responseData") or {}

    def get_version(self):
        d = self._request("GetVersion")
        return types.SimpleNamespace(obs_version=d.get("obsVersion"), obs_web_socket_version=d.get("obsWebSocketVersion"))

    def get_record_status(self):
        d = self._request("GetRecordStatus")
        return types.SimpleNamespace(output_active=bool(d.get("outputActive")), output_paused=bool(d.get("outputPaused")))

    def start_record(self):
        self._request("StartRecord")

    def stop_record(self):
        d = self._request("StopRecord")
        return types.SimpleNamespace(output_path=d.get("outputPath"))

    def disconnect(self) -> None:
        self._ws.close()

    def __del__(self):
        try:
            self._ws.close()
        except Exception:
            pass
