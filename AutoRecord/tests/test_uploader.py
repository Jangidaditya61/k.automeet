import os
import time
from pathlib import Path

import pytest

import uploader as up

URL = "http://10.0.8.36:8470/upload"


def cfg(tmp_path, **kw):
    base = {"upload_url": URL, "upload_key": "k" * 20, "recordings_dir": str(tmp_path / "Rec"),
            "upload_min_age_sec": 60, "keep_uploaded_days": 3}
    base.update(kw)
    return base


def make(tmp_path, name, size=100, age=120):
    d = tmp_path / "Rec"
    d.mkdir(exist_ok=True)
    p = d / name
    p.write_bytes(b"v" * size)
    t = time.time() - age
    os.utime(p, (t, t))
    return p


class Fake:
    def __init__(self, outcomes=None):
        self.calls, self.outcomes = [], list(outcomes or [])

    def __call__(self, c, path, should_abort=None):
        self.calls.append(Path(path).name)
        out = self.outcomes.pop(0) if self.outcomes else "uploaded"
        if isinstance(out, Exception):
            raise out
        return out


def uploader(tmp_path, fake, **kw):
    clock = kw.pop("clock", None)
    extra = {"mono": clock} if clock else {}
    return up.Uploader(cfg(tmp_path, **kw.pop("cfg", {})), tmp_path, upload=fake, **kw, **extra)


def test_enabled_needs_both_url_and_key():
    assert up.enabled({"upload_url": URL, "upload_key": "x"})
    assert not up.enabled({"upload_url": URL, "upload_key": ""})
    assert not up.enabled({"upload_url": "", "upload_key": "x"})
    assert not up.enabled({})


def test_nothing_is_sent_when_uploading_is_off(tmp_path):
    make(tmp_path, "a.mp4")
    fake = Fake()
    u = uploader(tmp_path, fake, cfg={"upload_url": ""})
    assert u.run_once() == {"uploaded": 0, "failed": 0, "waiting": 0} and fake.calls == []


def test_only_finished_video_files_are_picked_up(tmp_path):
    make(tmp_path, "done.mp4", age=300)
    make(tmp_path, "older.mkv", age=900)
    make(tmp_path, "fresh.mp4", age=5)            # still being written
    make(tmp_path, "empty.mp4", size=0)
    make(tmp_path, "notes.txt")
    make(tmp_path, "movie.mp4.part")
    make(tmp_path, ".hidden.mp4")
    (tmp_path / "Rec" / "uploaded").mkdir()
    make(tmp_path, "uploaded/old.mp4") if False else (tmp_path / "Rec" / "uploaded" / "old.mp4").write_bytes(b"x")
    u = uploader(tmp_path, Fake())
    assert [p.name for p in u.pending()] == ["older.mkv", "done.mp4"]   # oldest first


def test_sent_files_move_to_uploaded_and_are_kept_for_a_while(tmp_path):
    make(tmp_path, "a.mp4")
    fake = Fake()
    u = uploader(tmp_path, fake)
    assert u.run_once()["uploaded"] == 1
    assert fake.calls == ["a.mp4"]
    assert not (tmp_path / "Rec" / "a.mp4").exists() and (tmp_path / "Rec" / "uploaded" / "a.mp4").exists()
    assert u.run_once()["uploaded"] == 0   # not sent again


def test_zero_keep_days_deletes_right_after_sending(tmp_path):
    make(tmp_path, "a.mp4")
    u = uploader(tmp_path, Fake(), cfg={"keep_uploaded_days": 0})
    u.run_once()
    assert not (tmp_path / "Rec" / "a.mp4").exists() and not (tmp_path / "Rec" / "uploaded" / "a.mp4").exists()


def test_old_local_copies_are_deleted_but_never_unsent_files(tmp_path):
    keep = make(tmp_path, "unsent.mp4", age=10 * 86400)
    up_dir = tmp_path / "Rec" / "uploaded"
    up_dir.mkdir()
    old, new = up_dir / "old.mp4", up_dir / "new.mp4"
    old.write_bytes(b"x"); new.write_bytes(b"x")
    os.utime(old, (time.time() - 5 * 86400,) * 2)
    u = uploader(tmp_path, Fake(["rejected"]))   # outcome string is irrelevant; the file is still "sent"
    u.purge()
    assert not old.exists() and new.exists() and keep.exists()


def test_keep_forever_with_minus_one(tmp_path):
    d = tmp_path / "Rec" / "uploaded"; d.mkdir(parents=True)
    f = d / "ancient.mp4"; f.write_bytes(b"x"); os.utime(f, (1, 1))
    uploader(tmp_path, Fake(), cfg={"keep_uploaded_days": -1}).purge()
    assert f.exists()


def test_nothing_is_sent_during_a_meeting_or_while_obs_records(tmp_path):
    make(tmp_path, "a.mp4")
    fake = Fake()
    assert uploader(tmp_path, fake, busy=lambda: True).run_once()["waiting"] == 1
    assert uploader(tmp_path, fake, obs_recording=lambda: True).run_once()["waiting"] == 1
    assert fake.calls == []


def test_obs_is_only_asked_when_files_are_waiting(tmp_path):
    asked = []
    u = uploader(tmp_path, Fake(), obs_recording=lambda: asked.append(1) or False)
    u.run_once()
    assert asked == []
    make(tmp_path, "a.mp4")
    u.run_once()
    assert asked == [1]


def test_a_meeting_starting_mid_upload_pauses_it_and_keeps_the_file(tmp_path):
    make(tmp_path, "a.mp4"); make(tmp_path, "b.mp4")
    fake = Fake([up.UploadAborted()])
    u = uploader(tmp_path, fake)
    r = u.run_once()
    assert r["uploaded"] == 0 and r["waiting"] >= 1 and fake.calls == ["a.mp4"]
    assert (tmp_path / "Rec" / "a.mp4").exists() and (tmp_path / "Rec" / "b.mp4").exists()


def test_failures_keep_the_file_and_retry_with_a_growing_pause(tmp_path):
    make(tmp_path, "a.mp4")
    now = [1000.0]
    fake = Fake([ConnectionRefusedError("down"), ConnectionRefusedError("down"), "uploaded"])
    u = uploader(tmp_path, fake, clock=lambda: now[0])
    assert u.run_once()["failed"] == 1 and fake.calls == ["a.mp4"]
    assert u.run_once()["waiting"] == 1 and len(fake.calls) == 1        # still inside the 1 minute pause
    now[0] += 61
    assert u.run_once()["failed"] == 1 and len(fake.calls) == 2
    now[0] += 61
    assert u.run_once()["waiting"] == 1 and len(fake.calls) == 2        # second pause is 2 minutes
    now[0] += 120
    assert u.run_once()["uploaded"] == 1 and len(fake.calls) == 3
    assert (tmp_path / "Rec" / "uploaded" / "a.mp4").exists()


def test_the_pause_never_grows_beyond_half_an_hour(tmp_path):
    make(tmp_path, "a.mp4")
    now = [0.0]
    u = uploader(tmp_path, Fake([OSError("x")] * 20), clock=lambda: now[0])
    pauses = []
    for _ in range(12):
        u.run_once()
        pauses.append(u.retry["a.mp4"][1] - now[0])
        now[0] = u.retry["a.mp4"][1] + 1
    assert pauses[:4] == [60, 120, 240, 480] and max(pauses) == up.MAX_PAUSE_SEC == 1800


def test_unreachable_server_stops_the_pass_but_a_rejected_file_does_not(tmp_path):
    make(tmp_path, "a.mp4", age=300); make(tmp_path, "b.mp4", age=200)
    fake = Fake([ConnectionRefusedError("down")])
    uploader(tmp_path, fake).run_once()
    assert fake.calls == ["a.mp4"]                       # b.mp4 not even tried
    make(tmp_path, "c.mp4", age=300); make(tmp_path, "d.mp4", age=200)
    for p in (tmp_path / "Rec").glob("[ab].mp4"):
        p.unlink()
    fake2 = Fake([up.UploadRejected(422, "checksum"), "uploaded"])
    r = uploader(tmp_path, fake2).run_once()
    assert fake2.calls == ["c.mp4", "d.mp4"] and r["failed"] == 1 and r["uploaded"] == 1


def test_server_already_having_the_file_counts_as_sent(tmp_path):
    make(tmp_path, "a.mp4")
    u = uploader(tmp_path, Fake(["exists"]))
    assert u.run_once()["uploaded"] == 1 and (tmp_path / "Rec" / "uploaded" / "a.mp4").exists()


def test_status_counts_everything_waiting_even_fresh_files(tmp_path):
    make(tmp_path, "a.mp4", size=2_000_000, age=500); make(tmp_path, "b.mp4", size=1_000_000, age=1)
    n, mb = uploader(tmp_path, Fake()).status()
    assert n == 2 and round(mb) == 3


# ---- where OBS records
def obs_tree(tmp_path, ini, user_ini="[Basic]\nProfile=Untitled\nProfileDir=Untitled\n", profile="Untitled"):
    obs = tmp_path / "OBS-Studio-33.0.3"
    conf = obs / "config" / "obs-studio"
    (conf / "basic" / "profiles" / profile).mkdir(parents=True)
    (conf / "basic" / "profiles" / profile / "basic.ini").write_text(ini, encoding="utf-8-sig")
    (conf / "user.ini").write_text(user_ini, encoding="utf-8-sig")
    return obs


def test_recordings_folder_is_read_from_the_active_obs_profile(tmp_path):
    obs = obs_tree(tmp_path, "[Output]\nMode=Simple\n[SimpleOutput]\nFilePath=D:\\\\Meet\\\\Rec\n[AdvOut]\nRecFilePath=E:\\\\other\n")
    assert str(up.recordings_dir({"obs_dir": str(obs)}, tmp_path / "AutoRecord")).replace("\\", "/") == "D:/Meet/Rec"


def test_advanced_output_mode_uses_the_advanced_folder(tmp_path):
    obs = obs_tree(tmp_path, "[Output]\nMode=Advanced\n[SimpleOutput]\nFilePath=D:\\\\a\n[AdvOut]\nRecFilePath=E:\\\\b\n")
    assert str(up.recordings_dir({"obs_dir": str(obs)}, tmp_path)).replace("\\", "/") == "E:/b"


def test_unc_folders_and_other_profiles_work(tmp_path):
    obs = obs_tree(tmp_path, "[SimpleOutput]\nFilePath=\\\\\\\\srv\\\\share\\\\rec\n", user_ini="[Basic]\nProfile=Work\n", profile="Work")
    assert str(up.recordings_dir({"obs_dir": str(obs)}, tmp_path)).replace("\\", "/") == "//srv/share/rec"


def test_without_a_profile_folder_the_default_next_to_obs_is_used(tmp_path):
    obs = tmp_path / "OBS-Studio-33.0.3"; obs.mkdir()
    assert up.recordings_dir({"obs_dir": str(obs)}, tmp_path / "AutoRecord") == tmp_path / "Recordings"
    assert up.recordings_dir({}, tmp_path / "AutoRecord") == tmp_path / "Recordings"


def test_config_setting_wins(tmp_path):
    obs = obs_tree(tmp_path, "[SimpleOutput]\nFilePath=D:\\\\x\n")
    assert up.recordings_dir({"obs_dir": str(obs), "recordings_dir": "Z:/mine"}, tmp_path) == Path("Z:/mine")


def test_bad_upload_url_is_reported_not_crashed(tmp_path):
    p = make(tmp_path, "a.mp4")
    with pytest.raises(ValueError):
        up.upload_file({"upload_url": "ftp://x/y", "upload_key": "k"}, p)
    ok, msg = up.check_server({"upload_url": "not a url", "upload_key": "k"})
    assert ok is False and msg
