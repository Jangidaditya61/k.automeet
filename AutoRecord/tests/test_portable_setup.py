"""The portable OBS next to AutoRecord: finding it, reading its WebSocket settings, one-time setup."""
import json
import subprocess
import types

import pytest

import obs_autorecord as oa

BOM = "\ufeff"


def make_layout(tmp_path, version="33.0.3", websocket=None, with_profile=True, ini_nl="\r\n"):
    root = tmp_path / "Custom OBS"
    obs = root / f"OBS-Studio-{version}"
    (obs / "bin" / "64bit").mkdir(parents=True)
    (obs / "bin" / "64bit" / "obs64.exe").write_bytes(b"MZ")
    auto = root / "AutoRecord"
    auto.mkdir()
    cfg_dir = obs / "config" / "obs-studio"
    if websocket is not None:
        ws = cfg_dir / "plugin_config" / "obs-websocket" / "config.json"
        ws.parent.mkdir(parents=True)
        ws.write_text(json.dumps(websocket), encoding="utf-8")
    if with_profile:
        ini = cfg_dir / "basic" / "profiles" / "Untitled" / "basic.ini"
        ini.parent.mkdir(parents=True)
        text = ini_nl.join(["[General]", "Name=Untitled", "", "[SimpleOutput]", r"FilePath=C:\\Users\\Someone\\Videos", "RecFormat2=hybrid_mp4", "VBitrate=6000", ""])
        with open(ini, "w", encoding="utf-8-sig", newline="") as fh:
            fh.write(text)
    return root, obs, auto


def test_finds_the_portable_obs_and_ignores_folders_without_obs64(tmp_path):
    root, obs, auto = make_layout(tmp_path)
    (root / "OBS-Studio-33.0.3-Windows-x64").mkdir()          # the leftover zip-named folder: no obs64.exe inside
    assert oa.find_obs_dir(root) == obs


def test_newest_version_wins_numerically(tmp_path):
    root, obs, auto = make_layout(tmp_path, "33.0.3")
    for v in ("33.0.10", "33.0.9"):
        d = root / f"OBS-Studio-{v}" / "bin" / "64bit"
        d.mkdir(parents=True)
        (d / "obs64.exe").write_bytes(b"MZ")
    assert oa.find_obs_dir(root).name == "OBS-Studio-33.0.10"


def test_no_portable_obs_falls_back_to_the_standard_install_path(tmp_path):
    auto = tmp_path / "AutoRecord"
    auto.mkdir()
    cfg = oa.load_config(auto, env={})
    assert cfg["obs_path"].lower().endswith(r"program files\obs-studio\bin\64bit\obs64.exe") and "obs_dir" not in cfg


def test_port_and_password_come_from_the_portable_obs_itself(tmp_path):
    root, obs, auto = make_layout(tmp_path, websocket={"server_enabled": True, "server_port": 4466, "server_password": "pw-from-obs", "auth_required": True})
    cfg = oa.load_config(auto, env={})
    assert cfg["obs_password"] == "pw-from-obs" and cfg["obs_port"] == 4466 and cfg["ws_enabled"] is True
    assert cfg["obs_path"] == str(obs / "bin" / "64bit" / "obs64.exe")


def test_auth_turned_off_in_obs_means_empty_password(tmp_path):
    root, obs, auto = make_layout(tmp_path, websocket={"server_enabled": True, "server_port": 4455, "server_password": "x", "auth_required": False})
    assert oa.load_config(auto, env={})["obs_password"] == ""


def test_settings_file_and_environment_override(tmp_path):
    root, obs, auto = make_layout(tmp_path, websocket={"server_enabled": True, "server_port": 4466, "server_password": "pw"})
    (auto / "obs_autorecord.json").write_text('{"detect": "known", "obs_port": "4500", "stop_debounce_sec": 30}', encoding="utf-8-sig")
    cfg = oa.load_config(auto, env={})
    assert cfg["detect"] == "known" and cfg["obs_port"] == 4500 and cfg["stop_debounce_sec"] == 30 and cfg["obs_password"] == "pw"
    assert oa.load_config(auto, env={"OBS_WS_PASSWORD": "env"})["obs_password"] == "env"


def test_unreadable_obs_settings_give_defaults_not_a_crash(tmp_path):
    root, obs, auto = make_layout(tmp_path)
    ws = oa.websocket_config_path(obs)
    ws.parent.mkdir(parents=True)
    ws.write_text("{not json", encoding="utf-8")
    cfg = oa.load_config(auto, env={})
    assert cfg["obs_port"] == oa.PORTABLE_WS_PORT and cfg["obs_password"] == "" and cfg["ws_enabled"] is False


# ------------------------------------------------------------------ one-time setup
def run_setup(auto, recordings=r"C:\Users\Me\Desktop\Custom OBS\Recordings", running=False, monkeypatch=None):
    monkeypatch.setattr(oa, "is_process_running", lambda *a, **k: running)
    cfg = oa.load_config(auto, env={})
    return oa.cmd_setup(cfg, recordings)


def test_setup_turns_on_websocket_keeps_obs_password_and_moves_port(tmp_path, monkeypatch, capsys):
    root, obs, auto = make_layout(tmp_path, websocket={"alerts_enabled": True, "auth_required": True, "first_load": True,
                                                       "server_enabled": False, "server_password": "made-by-obs", "server_port": 4455})
    assert run_setup(auto, monkeypatch=monkeypatch) == 0
    ws = json.loads(oa.websocket_config_path(obs).read_text(encoding="utf-8"))
    assert ws["server_enabled"] is True and ws["server_password"] == "made-by-obs" and ws["server_port"] == oa.PORTABLE_WS_PORT
    assert ws["first_load"] is False and ws["alerts_enabled"] is False and ws["auth_required"] is True
    assert "made-by-obs" not in capsys.readouterr().out          # the password is never printed


def test_setup_creates_a_password_when_there_is_none_and_keeps_a_custom_port(tmp_path, monkeypatch):
    root, obs, auto = make_layout(tmp_path, websocket={"server_enabled": False, "server_port": 4999, "server_password": ""})
    assert run_setup(auto, monkeypatch=monkeypatch) == 0
    ws = json.loads(oa.websocket_config_path(obs).read_text(encoding="utf-8"))
    assert len(ws["server_password"]) >= 16 and ws["server_port"] == 4999


def test_setup_works_before_obs_has_ever_run(tmp_path, monkeypatch):
    root, obs, auto = make_layout(tmp_path, with_profile=False)
    assert run_setup(auto, monkeypatch=monkeypatch) == 0
    ws = json.loads(oa.websocket_config_path(obs).read_text(encoding="utf-8"))
    assert ws["server_enabled"] is True and ws["server_password"] and ws["server_port"] == oa.PORTABLE_WS_PORT


def test_setup_sets_the_recordings_folder_and_keeps_bom_line_endings_and_other_keys(tmp_path, monkeypatch):
    root, obs, auto = make_layout(tmp_path, websocket={"server_enabled": False, "server_password": "p"})
    assert run_setup(auto, monkeypatch=monkeypatch) == 0
    ini = obs / "config" / "obs-studio" / "basic" / "profiles" / "Untitled" / "basic.ini"
    raw = ini.read_bytes()
    assert raw.startswith(b"\xef\xbb\xbf") and b"\r\n" in raw and b"\n" not in raw.replace(b"\r\n", b"")
    text = raw.decode("utf-8-sig")
    assert r"FilePath=C:\\Users\\Me\\Desktop\\Custom OBS\\Recordings" in text
    assert "RecFormat2=hybrid_mp4" in text and "VBitrate=6000" in text and "Name=Untitled" in text


def test_setup_refuses_while_this_obs_is_open_and_changes_nothing(tmp_path, monkeypatch, capsys):
    root, obs, auto = make_layout(tmp_path, websocket={"server_enabled": False, "server_password": "p"})
    before = oa.websocket_config_path(obs).read_text(encoding="utf-8")
    assert run_setup(auto, running=True, monkeypatch=monkeypatch) == 1
    assert "Close this OBS" in capsys.readouterr().out
    assert oa.websocket_config_path(obs).read_text(encoding="utf-8") == before


def test_setup_without_a_portable_obs_explains_itself(tmp_path, capsys):
    auto = tmp_path / "AutoRecord"
    auto.mkdir()
    assert oa.cmd_setup(oa.load_config(auto, env={})) == 1
    assert "Portable OBS not found" in capsys.readouterr().out


def test_setup_twice_changes_nothing_the_second_time(tmp_path, monkeypatch):
    root, obs, auto = make_layout(tmp_path, websocket={"server_enabled": False, "server_password": "p"})
    run_setup(auto, monkeypatch=monkeypatch)
    ini = obs / "config" / "obs-studio" / "basic" / "profiles" / "Untitled" / "basic.ini"
    ws = oa.websocket_config_path(obs)
    snap = (ini.read_bytes(), ws.read_bytes())
    run_setup(auto, monkeypatch=monkeypatch)
    assert (ini.read_bytes(), ws.read_bytes()) == snap


@pytest.mark.parametrize("text,expected", [
    ("[A]\nx=1\n[B]\nFilePath=old\ny=2\n", "[A]\nx=1\n[B]\nFilePath=new\ny=2\n"),
    ("[B]\ny=2\n", "[B]\ny=2\nFilePath=new\n"),
    ("[A]\nx=1\n", "[A]\nx=1\n\n[B]\nFilePath=new\n"),
    ("[A]\nFilePath=keep\n[B]\nz=1\n\n[C]\nq=1\n", "[A]\nFilePath=keep\n[B]\nz=1\nFilePath=new\n\n[C]\nq=1\n"),
])
def test_set_ini_value_only_touches_its_own_section(text, expected):
    assert oa.set_ini_value(text, "B", "FilePath", "new") == expected


# ------------------------------------------------------------------ launching and "is this OBS already running"
def fake_tasklist(monkeypatch, rows):
    out = "\n".join('"obs64.exe","%d","Console","1","100,000 K"' % pid for pid in rows)
    monkeypatch.setattr(oa.subprocess, "run", lambda *a, **k: types.SimpleNamespace(stdout=out))


def test_another_obs_install_does_not_count_as_this_one(monkeypatch):
    fake_tasklist(monkeypatch, [111])
    monkeypatch.setattr(oa, "_process_image", lambda pid: r"C:\Program Files\obs-studio\bin\64bit\obs64.exe")
    assert oa.is_process_running("obs64.exe") is True
    assert oa.is_process_running("obs64.exe", r"C:\Users\Me\Desktop\Custom OBS\OBS-Studio-33.0.3\bin\64bit\obs64.exe") is False


def test_this_obs_running_is_recognised_whatever_the_letter_case(monkeypatch):
    fake_tasklist(monkeypatch, [111, 222])
    images = {111: r"C:\Program Files\obs-studio\bin\64bit\obs64.exe", 222: r"c:\users\me\desktop\custom obs\obs-studio-33.0.3\bin\64bit\obs64.exe"}
    monkeypatch.setattr(oa, "_process_image", images.get)
    assert oa.is_process_running("obs64.exe", r"C:\Users\Me\Desktop\Custom OBS\OBS-Studio-33.0.3\bin\64bit\obs64.exe") is True


def test_an_unreadable_process_is_assumed_to_be_this_obs(monkeypatch):
    fake_tasklist(monkeypatch, [111])
    monkeypatch.setattr(oa, "_process_image", lambda pid: "")
    assert oa.is_process_running("obs64.exe", r"C:\x\obs64.exe") is True


def test_nothing_running_and_tasklist_failure_both_mean_not_running(monkeypatch):
    fake_tasklist(monkeypatch, [])
    assert oa.is_process_running("obs64.exe") is False

    def boom(*a, **k):
        raise OSError("no tasklist")

    monkeypatch.setattr(oa.subprocess, "run", boom)
    assert oa.is_process_running("obs64.exe") is False


def test_launch_starts_obs_minimised_from_its_own_folder_only_when_it_is_not_running(tmp_path, monkeypatch):
    exe = tmp_path / "bin" / "64bit" / "obs64.exe"
    exe.parent.mkdir(parents=True)
    exe.write_bytes(b"MZ")
    started = []
    monkeypatch.setattr(oa.subprocess, "Popen", lambda args, **kw: started.append((args, kw)))
    monkeypatch.setattr(oa, "is_process_running", lambda *a, **k: False)
    assert oa.launch_obs(str(exe)) is True
    args, kw = started[0]
    assert args[0] == str(exe) and "--minimize-to-tray" in args and kw["cwd"] == str(exe.parent)
    monkeypatch.setattr(oa, "is_process_running", lambda *a, **k: True)
    assert oa.launch_obs(str(exe)) is False and len(started) == 1
    assert oa.launch_obs(str(tmp_path / "missing.exe")) is False
