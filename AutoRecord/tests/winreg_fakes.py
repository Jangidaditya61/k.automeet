"""Fake Windows registry used by the detection tests."""
import types


# ------------------------------------------------------------------ fake winreg
class FakeKey:
    def __init__(self, children=None, values=None):
        self.children = children or {}
        self.values = values or {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def filetime(epoch):
    return int((epoch + 11644473600) * 10_000_000)


def build_registry(now):
    mic = FakeKey({
        "NonPackaged": FakeKey({
            "c:#program files#zoom#bin#zoom.exe": FakeKey(values={"LastUsedTimeStart": filetime(now - 60), "LastUsedTimeStop": 0}),
            "c:#old#whatsapp.exe": FakeKey(values={"LastUsedTimeStart": filetime(now - 900), "LastUsedTimeStop": filetime(now - 600)}),
            "c:#stale#teams.exe": FakeKey(values={"LastUsedTimeStart": filetime(now - 30 * 3600), "LastUsedTimeStop": 0}),
        }),
        "msteams_8wekyb3d8bbwe": FakeKey(values={"LastUsedTimeStart": filetime(now - 5), "LastUsedTimeStop": 0}),
    })
    return mic


def make_winreg(mic):
    mod = types.ModuleType("winreg")
    mod.HKEY_CURRENT_USER = "HKCU"

    def OpenKey(parent, path):
        if parent == "HKCU":
            if not path.endswith("\\microphone") and "\\NonPackaged" not in path:
                raise OSError("not found")
            node = mic
            if path.endswith("\\NonPackaged"):
                node = mic.children["NonPackaged"]
            return node
        if path not in parent.children:
            raise OSError("not found")
        return parent.children[path]

    def EnumKey(key, idx):
        names = list(key.children)
        if idx >= len(names):
            raise OSError("no more")
        return names[idx]

    def QueryValueEx(key, name):
        if name not in key.values:
            raise OSError("no value")
        return key.values[name], 4

    mod.OpenKey, mod.EnumKey, mod.QueryValueEx = OpenKey, EnumKey, QueryValueEx
    return mod

