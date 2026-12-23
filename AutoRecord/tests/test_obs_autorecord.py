"""obs_autorecord.py: auto start/stop for the portable OBS in Custom OBS. Windows pieces are faked."""
import sys
import time
import types

import pytest

import obs_autorecord as oa
from winreg_fakes import FakeKey, filetime, make_winreg


# ------------------------------------------------------------------ fakes
class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def __call__(self):
        return self.t

    def advance(self, seconds):
        self.t += seconds


class FakeObs:
    """Stands in for the obsws_lite ReqClient and for OBS itself."""

    def __init__(self):
        self.down = False
        self.active = False
        self.starts = 0
        self.stops = 0

    def factory(self, cfg):
        if self.down:
            raise ConnectionRefusedError("OBS is not running")
        return self

    def get_record_status(self):
        if self.down:
            raise ConnectionRefusedError("lost")
        return types.SimpleNamespace(output_active=self.active)

    def start_record(self):
        self.active = True
        self.starts += 1

    def stop_record(self):
        if self.down:
            raise ConnectionRefusedError("lost")
        self.active = False
        self.stops += 1
        return types.SimpleNamespace(output_path=r"C:\Videos\meeting.mp4")


class Harness:
    def __init__(self, cfg_over=None):
        self.cfg = dict(oa.DEFAULTS)
        self.cfg.update(cfg_over or {})
        self.clock = FakeClock()
        self.obs = FakeObs()
        self.label = None
        self.launches = 0

        def launcher():
            self.launches += 1
            return True

        self.rec = oa.AutoRecorder(self.cfg, lambda: self.label, self.obs.factory, launcher=launcher, clock=self.clock)

    def run_for(self, seconds, label="zoom", step=2):
        self.label = label
        for _ in range(int(seconds / step)):
            self.clock.advance(step)
            self.rec.tick()


# ------------------------------------------------------------------ the start/stop behaviour
def test_records_when_meeting_starts_and_stops_when_it_ends():
    h = Harness()
    h.run_for(2)
    assert not h.obs.active                       # not yet: waiting out the 4 s start delay
    h.run_for(4)
    assert h.obs.active and h.obs.starts == 1
    h.run_for(60)
    assert h.obs.starts == 1                      # started once, not again every tick
    h.run_for(80, label=None)
    assert h.obs.active                           # 90 s of silence needed before stopping
    h.run_for(12, label=None)
    assert not h.obs.active and h.obs.stops == 1


def test_short_microphone_blip_is_not_a_meeting():
    h = Harness()
    h.run_for(2)                                  # 2 s of mic use, e.g. a voice message
    h.run_for(30, label=None)
    assert h.obs.starts == 0


def test_brief_mic_release_inside_a_meeting_does_not_split_the_recording():
    h = Harness()
    h.run_for(10)
    h.run_for(6, label=None)                      # someone unmutes/remutes: mic freed for 6 s
    h.run_for(20)
    assert h.obs.starts == 1 and h.obs.stops == 0 and h.obs.active


def test_second_meeting_gets_its_own_recording():
    h = Harness()
    h.run_for(10)
    h.run_for(100, label=None)
    h.run_for(10, label="teams")
    assert h.obs.starts == 2 and h.obs.stops == 1 and h.obs.active


def test_does_not_touch_a_recording_the_user_started():
    h = Harness()
    h.obs.active = True                           # user pressed Start Recording by hand
    h.run_for(20)
    h.run_for(30, label=None)
    assert h.obs.starts == 0 and h.obs.stops == 0 and h.obs.active


def test_does_not_restart_after_the_user_stops_it_during_a_meeting():
    h = Harness()
    h.run_for(10)
    assert h.obs.active
    h.obs.active = False                          # user stopped it by hand, meeting goes on
    h.run_for(60)
    assert h.obs.starts == 1
    h.run_for(20, label=None)                     # meeting ends: nothing to stop
    assert h.obs.stops == 0


def test_obs_not_running_is_launched_then_recording_starts_when_it_is_ready():
    h = Harness()
    h.obs.down = True
    h.run_for(12)
    assert h.launches == 1                        # opened OBS once
    assert h.obs.starts == 0
    h.run_for(40)
    assert h.launches == 1                        # 90 s cool-down, no launch storm
    h.obs.down = False                            # OBS finished starting
    h.run_for(10)
    assert h.obs.active and h.obs.starts == 1


def test_launching_obs_can_be_turned_off():
    h = Harness({"launch_obs": False})
    h.obs.down = True
    h.run_for(30)
    assert h.launches == 0


def test_long_stuck_microphone_flag_stops_at_the_safety_limit_and_does_not_restart():
    h = Harness({"max_recording_min": 1})
    h.run_for(10)
    assert h.obs.active
    h.run_for(70)
    assert not h.obs.active and h.obs.stops == 1
    h.run_for(120)
    assert h.obs.starts == 1                      # still the same "meeting": no restart


def test_gives_up_after_three_failed_stops_and_is_ready_for_the_next_meeting():
    h = Harness()
    h.run_for(10)
    h.obs.down = True                             # OBS crashed mid-meeting
    h.run_for(120, label=None)
    assert not h.rec.recording
    h.obs.down = False
    h.obs.active = False
    h.run_for(10, label="zoom")
    assert h.obs.starts == 2


def test_detection_error_does_not_end_the_recording():
    h = Harness()
    h.run_for(10)

    def boom():
        raise RuntimeError("registry hiccup")

    h.rec.detect = boom
    for _ in range(20):
        h.clock.advance(2)
        h.rec.tick()
    assert h.obs.active and h.obs.stops == 0


def test_run_stops_a_recording_it_started_when_the_program_exits():
    h = Harness()
    h.label = "zoom"
    ticks = {"n": 0}

    def sleep(seconds):
        h.clock.advance(seconds)
        ticks["n"] += 1
        if ticks["n"] > 6:
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        h.rec.run(sleep=sleep)
    assert h.obs.starts == 1 and h.obs.stops == 1 and not h.obs.active


# ------------------------------------------------------------------ detection
def registry(now, extra=None):
    apps = {
        "c:#program files#obs-studio#bin#64bit#obs64.exe": FakeKey(values={"LastUsedTimeStart": filetime(now - 600), "LastUsedTimeStop": 0}),
        "c:#program files#google#chrome#application#chrome.exe": FakeKey(values={"LastUsedTimeStart": filetime(now - 30), "LastUsedTimeStop": 0}),
        "c:#old#zoom.exe": FakeKey(values={"LastUsedTimeStart": filetime(now - 900), "LastUsedTimeStop": filetime(now - 600)}),
    }
    apps.update(extra or {})
    return FakeKey({"NonPackaged": FakeKey(apps)})


@pytest.fixture
def fake_registry(monkeypatch):
    def install(extra=None):
        monkeypatch.setattr(oa, "winreg", make_winreg(registry(time.time(), extra)))

    return install


def test_any_mode_sees_a_browser_tab_and_ignores_obs_itself(fake_registry):
    fake_registry()
    assert oa.make_detector(dict(oa.DEFAULTS))() == "chrome"


def test_obs_alone_holding_the_microphone_is_not_a_meeting(fake_registry, monkeypatch):
    fake_registry()
    monkeypatch.setattr(oa, "apps_using_microphone", lambda: ["c:#program files#obs-studio#bin#64bit#obs64.exe"])
    assert oa.make_detector(dict(oa.DEFAULTS), mic_fn=oa.apps_using_microphone)() is None


def test_any_mode_picks_up_an_app_nobody_listed(fake_registry):
    fake_registry({"c:#apps#gotomeeting#g2mui.exe": FakeKey(values={"LastUsedTimeStart": filetime(time.time() - 5), "LastUsedTimeStop": 0})})
    apps = oa.apps_using_microphone()
    assert any("g2mui" in a for a in apps)


def test_extra_ignore_apps_are_honoured():
    cfg = dict(oa.DEFAULTS, extra_ignore_apps=["dictation"])
    detect = oa.make_detector(cfg, mic_fn=lambda: ["c:#tools#dictation.exe"])
    assert detect() is None


def test_known_mode_uses_window_titles_for_browsers_and_skips_unknown_apps():
    cfg = dict(oa.DEFAULTS, detect="known")
    chrome = ["c:#program files#google#chrome#application#chrome.exe"]
    assert oa.make_detector(cfg, mic_fn=lambda: chrome, titles_fn=lambda: ["Meet - abc-defg-hij - Google Chrome"])() == "Google Meet"
    assert oa.make_detector(cfg, mic_fn=lambda: chrome, titles_fn=lambda: ["YouTube - Google Chrome"])() is None
    assert oa.make_detector(cfg, mic_fn=lambda: ["c:#apps#random#tool.exe"], titles_fn=lambda: [])() is None
    assert oa.make_detector(cfg, mic_fn=lambda: ["msteams_8wekyb3d8bbwe"], titles_fn=lambda: [])() == "Teams"
    extra = dict(cfg, extra_call_hints={"gotomeeting": "GoToMeeting"})
    assert oa.make_detector(extra, mic_fn=lambda: ["c:#apps#gotomeeting#g2mui.exe"], titles_fn=lambda: [])() == "GoToMeeting"


def test_stale_microphone_flag_from_a_crashed_app_is_ignored(fake_registry):
    now = time.time()
    fake_registry({"c:#crashed#app.exe": FakeKey(values={"LastUsedTimeStart": filetime(now - 30 * 3600), "LastUsedTimeStop": 0})})
    assert not any("crashed" in a for a in oa.apps_using_microphone())


@pytest.mark.parametrize("app_id,label", [
    ("c:#program files#zoom#bin#zoom.exe", "zoom"),
    ("msteams_8wekyb3d8bbwe", "msteams"),
    ("c:#program files#google#chrome#application#chrome.exe", "chrome"),
])
def test_app_label(app_id, label):
    assert oa.app_label(app_id) == label


# ------------------------------------------------------------------ settings (see test_portable_setup.py for the portable OBS)
def test_main_refuses_to_run_outside_windows(monkeypatch, capsys):
    monkeypatch.setattr(oa, "winreg", None)
    assert oa.main([]) == 2
    assert "Windows" in capsys.readouterr().out


# ------------------------------------------------------------------ detection through live audio sessions (no registry data)
@pytest.fixture
def fake_audio(monkeypatch):
    """Replaces the Core Audio query: a test sets fake_audio.sessions to [(state, pid), ...] (state 1 = active)."""
    import winaudio
    state = types.SimpleNamespace(sessions=[])
    monkeypatch.setattr(winaudio, "capture_sessions", lambda: list(state.sessions))
    return state


IMAGES = {
    10: r"C:\Program Files\Google\Chrome\Application\chrome.exe",
    11: r"C:\Program Files\OBS-Studio\bin\64bit\obs64.exe",
    12: r"C:\Program Files\WindowsApps\MSTeams\ms-teams.exe",
}


def test_audio_sessions_report_only_active_capture_streams(fake_audio):
    fake_audio.sessions = [(1, 10), (0, 12), (1, 0), (1, 99)]
    apps = oa.apps_using_microphone_sessions(image_of=lambda pid: IMAGES.get(pid, ""))
    assert apps == ["c:#program files#google#chrome#application#chrome.exe"]   # inactive, system and unreadable ones skipped


def test_audio_sessions_cover_every_microphone(fake_audio):
    fake_audio.sessions = [(1, 12), (1, 10)]
    apps = oa.apps_using_microphone_sessions(image_of=lambda pid: IMAGES[pid])
    assert [oa.app_label(a) for a in apps] == ["ms-teams", "chrome"]


def test_meeting_is_detected_from_audio_sessions_when_the_registry_is_empty(fake_audio, monkeypatch):
    monkeypatch.setattr(oa, "winreg", make_winreg(FakeKey({})))                 # this PC: no ConsentStore data at all
    monkeypatch.setattr(oa, "_process_image", lambda pid: IMAGES[pid])
    monkeypatch.setattr(oa.apps_using_microphone_sessions, "__defaults__", (lambda pid: IMAGES[pid],))
    fake_audio.sessions = [(1, 11), (1, 10)]   # OBS + Chrome
    assert oa.apps_using_microphone_registry() == []
    assert oa.make_detector(dict(oa.DEFAULTS))() == "chrome"


def test_obs_alone_in_audio_sessions_is_not_a_meeting(fake_audio, monkeypatch):
    monkeypatch.setattr(oa, "winreg", make_winreg(FakeKey({})))
    monkeypatch.setattr(oa.apps_using_microphone_sessions, "__defaults__", (lambda pid: IMAGES[pid],))
    fake_audio.sessions = [(1, 11)]
    assert oa.make_detector(dict(oa.DEFAULTS))() is None


def test_registry_and_sessions_are_merged_without_duplicates(fake_audio, fake_registry, monkeypatch):
    fake_registry()
    monkeypatch.setattr(oa.apps_using_microphone_sessions, "__defaults__", (lambda pid: IMAGES[pid],))
    fake_audio.sessions = [(1, 10), (1, 12)]
    apps = oa.apps_using_microphone()
    assert apps.count("c:#program files#google#chrome#application#chrome.exe") == 1
    assert any("ms-teams" in a for a in apps)


def test_failing_audio_query_does_not_hide_the_registry_result(fake_registry, monkeypatch):
    fake_registry()
    monkeypatch.setattr("winaudio.capture_sessions", lambda: (_ for _ in ()).throw(OSError("COM failed")))
    assert any("chrome" in a for a in oa.apps_using_microphone())


def test_a_failing_source_is_logged_once_not_every_poll(fake_registry, monkeypatch, caplog):
    fake_registry()
    monkeypatch.setattr("winaudio.capture_sessions", lambda: (_ for _ in ()).throw(OSError("COM failed")))
    oa._session_problem_logged.clear()
    with caplog.at_level("WARNING", logger="obs-autorecord"):
        for _ in range(5):
            oa.apps_using_microphone()
    assert sum("unavailable" in r.message for r in caplog.records) == 1
