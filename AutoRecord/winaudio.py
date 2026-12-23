"""Which processes are capturing from a microphone right now (Windows Core Audio). Standard library only
(ctypes), replacing pycaw + comtypes + psutil. Windows only."""
from __future__ import annotations

import ctypes
from ctypes import POINTER, WINFUNCTYPE, byref, c_int, c_uint, c_ulong, c_void_p, wintypes

HRESULT = ctypes.c_long
CLSCTX_INPROC_SERVER = 0x1
CLSCTX_ALL = 0x17
E_CAPTURE = 1                 # EDataFlow.eCapture
DEVICE_STATE_ACTIVE = 1
SESSION_STATE_ACTIVE = 1      # AudioSessionStateActive


class GUID(ctypes.Structure):
    _fields_ = [("Data1", c_ulong), ("Data2", ctypes.c_ushort), ("Data3", ctypes.c_ushort), ("Data4", ctypes.c_ubyte * 8)]

    def __init__(self, text: str):
        super().__init__()
        ole32.CLSIDFromString(text, byref(self))


ole32 = ctypes.OleDLL("ole32") if hasattr(ctypes, "OleDLL") else None   # None off Windows: only imports must work there

if ole32 is not None:
    ole32.CLSIDFromString.argtypes = [wintypes.LPCWSTR, POINTER(GUID)]
    ole32.CoCreateInstance.argtypes = [POINTER(GUID), c_void_p, wintypes.DWORD, POINTER(GUID), POINTER(c_void_p)]
    ole32.CoInitializeEx.argtypes = [c_void_p, wintypes.DWORD]

_CLSID_MMDeviceEnumerator = "{BCDE0395-E52F-467C-8E3D-C4579291692E}"
_IID_IMMDeviceEnumerator = "{A95664D2-9614-4F35-A746-DE8DB63617E6}"
_IID_IAudioSessionManager2 = "{77AA99A0-1BD6-484F-8BC7-2C654C9A9B6F}"
_IID_IAudioSessionControl2 = "{BFB7FF88-7239-4FC9-8FA2-07C950BE9C6D}"


def _method(obj: c_void_p, index: int, *argtypes):
    """Call slot `index` of a COM object's vtable: returns a function taking the arguments after `this`."""
    vtable = ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents
    proto = WINFUNCTYPE(HRESULT, c_void_p, *argtypes)
    func = proto(vtable[index])

    def call(*args):
        hr = func(obj, *args)
        if hr < 0:
            raise OSError(f"COM call failed: 0x{hr & 0xFFFFFFFF:08X}")
        return hr
    return call


def _release(obj) -> None:
    if obj:
        try:
            WINFUNCTYPE(c_ulong, c_void_p)(ctypes.cast(obj, POINTER(POINTER(c_void_p))).contents[2])(obj)
        except Exception:
            pass


def _query(obj: c_void_p, iid_text: str) -> c_void_p:
    iid, out = GUID(iid_text), c_void_p()
    _method(obj, 0, POINTER(GUID), POINTER(c_void_p))(byref(iid), byref(out))   # IUnknown::QueryInterface
    return out


def active_capture_pids() -> list[int]:
    """Process ids that have an ACTIVE capture stream on any active microphone (may repeat; excludes pid 0)."""
    return [pid for state, pid in capture_sessions() if state == SESSION_STATE_ACTIVE and pid > 0]


def capture_sessions() -> list[tuple[int, int]]:
    """(state, process id) of every audio session on every active microphone."""
    ole32.CoInitializeEx(None, 0)   # COINIT_MULTITHREADED; "already initialised" results are fine
    enumerator = c_void_p()
    ole32.CoCreateInstance(byref(GUID(_CLSID_MMDeviceEnumerator)), None, CLSCTX_INPROC_SERVER,
                           byref(GUID(_IID_IMMDeviceEnumerator)), byref(enumerator))
    found: list[tuple[int, int]] = []
    devices = c_void_p()
    try:
        _method(enumerator, 3, c_int, wintypes.DWORD, POINTER(c_void_p))(E_CAPTURE, DEVICE_STATE_ACTIVE, byref(devices))
        count = c_uint()
        _method(devices, 3, POINTER(c_uint))(byref(count))
        for i in range(count.value):
            device, manager, sessions = c_void_p(), c_void_p(), c_void_p()
            try:
                _method(devices, 4, c_uint, POINTER(c_void_p))(i, byref(device))
                iid = GUID(_IID_IAudioSessionManager2)
                _method(device, 3, POINTER(GUID), wintypes.DWORD, c_void_p, POINTER(c_void_p))(
                    byref(iid), CLSCTX_ALL, None, byref(manager))                    # IMMDevice::Activate
                _method(manager, 5, POINTER(c_void_p))(byref(sessions))             # GetSessionEnumerator
                n = c_int()
                _method(sessions, 3, POINTER(c_int))(byref(n))                      # GetCount
                for j in range(n.value):
                    control, control2 = c_void_p(), c_void_p()
                    try:
                        _method(sessions, 4, c_int, POINTER(c_void_p))(j, byref(control))   # GetSession
                        control2 = _query(control, _IID_IAudioSessionControl2)
                        state = c_int()
                        _method(control2, 3, POINTER(c_int))(byref(state))          # GetState
                        pid = wintypes.DWORD()
                        _method(control2, 14, POINTER(wintypes.DWORD))(byref(pid))  # GetProcessId
                        found.append((int(state.value), int(pid.value)))
                    except OSError:
                        continue
                    finally:
                        _release(control2)
                        _release(control)
            except OSError:
                continue                       # one broken microphone must not hide the others
            finally:
                _release(sessions)
                _release(manager)
                _release(device)
    finally:
        _release(devices)
        _release(enumerator)
    return found
