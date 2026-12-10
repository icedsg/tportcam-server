import json
import os
from unittest.mock import patch

from fastapi.testclient import TestClient

from camgrid_hub.cloud import CloudLink, CloudSettings, H264_ARGS, Pushers, audio_codec, ffmpeg_args, validate
from camgrid_hub.server import create_app
from tests.test_hub import fake_go2rtc, sim_cameras


def test_validate():
    assert validate("Ab12cd34Ef56", "k-123", "sub") == ""
    assert "stream id" in validate("bad id!", "k", "sub")
    assert "key" in validate("Ab12cd34Ef56", "", "sub")
    assert "key" in validate("Ab12cd34Ef56", "a b", "sub")
    assert "quality" in validate("Ab12cd34Ef56", "k", "4k")


def test_publish_sub_by_default_main_when_chosen(tmp_path):
    s = CloudSettings(tmp_path / "cloud.json", "rtmps://relay.test:1936/")
    s.links = {"cam_a": CloudLink("Ab12cd34Ef56", "k/+=1"), "cam_b": CloudLink("Zz12cd34Ef56", "k2", "main"),
               "cam_off": CloudLink("Off2cd34Ef56", "k3", enabled=False), "cam_gone": CloudLink("Gone2d34Ef56", "k4")}
    assert s.pushes({"cam_a", "cam_b", "cam_off"}) == {
        "cam_a": ("cam_a_sub", "rtmps://relay.test:1936/Ab12cd34Ef56?key=k%2F%2B%3D1"),
        "cam_b": ("cam_b", "rtmps://relay.test:1936/Zz12cd34Ef56?key=k2")}
    args = ffmpeg_args("ffmpeg", "rtsp://127.0.0.1:8554", "cam_a_sub", "rtmps://r/x?key=k")
    assert args[args.index("-i") + 1] == "rtsp://127.0.0.1:8554/cam_a_sub"
    assert args[-3:] == ["-f", "flv", "rtmps://r/x?key=k"]
    assert ["-map", "0:a:0?"] == args[args.index("0:v:0") + 1:args.index("0:v:0") + 3]
    assert ["-c:v", "copy"] == args[args.index("-c:v"):args.index("-c:v") + 2]
    assert ["-c:a", "libopus", "-ar", "48000", "-b:a", "64k"] == args[args.index("-c:a"):args.index("-rw_timeout")]
    assert args[args.index("-rw_timeout"):-3] == ["-rw_timeout", "5000000"]          # a dead relay ends the push
    assert args[args.index("-timeout") + 1] == "5000000" and args.index("-timeout") < args.index("-i")
    aac = ffmpeg_args("ffmpeg", "rtsp://127.0.0.1:8554", "cam_a_sub", "rtmps://r/x?key=k", audio="aac")
    assert ["-c:a", "aac", "-b:a", "96k"] == aac[aac.index("-c:a"):aac.index("-rw_timeout")]
    h264 = ffmpeg_args("ffmpeg", "rtsp://127.0.0.1:8554", "cam_a_sub", "rtmps://r/x?key=k", transcode=True)
    assert "copy" not in h264 and h264[h264.index("-c:v") + 1] == "libx264"
    assert h264.index("-use_wallclock_as_timestamps") < h264.index("-i") and h264[-3:] == args[-3:]
    assert H264_ARGS == ["-c:v", "libx264", "-r", "15", "-fps_mode", "cfr", "-g", "15", "-keyint_min", "15",
                         "-sc_threshold", "0", "-bf", "0", "-preset", "veryfast", "-tune", "zerolatency",
                         "-pix_fmt", "yuv420p", "-b:v", "800k", "-maxrate", "1000k", "-bufsize", "2000k"]
    assert h264[h264.index("-c:v"):h264.index("-c:a")] == H264_ARGS
    s.save()
    if os.name != "nt":
        assert os.stat(s.path).st_mode & 0o777 == 0o600
    again = CloudSettings(s.path)
    assert again.links["cam_b"] == s.links["cam_b"] and again.relay == "rtmps://cam.tport.stream:1936"


def test_pusher_log_hides_the_publish_key(capsys):
    from camgrid_hub.cloud import _log
    _log("cam_a", "Error opening output rtmps://r:1936/Ab12cd34Ef56?key=s3cr%2Bt&x=1: I/O error")
    assert capsys.readouterr().out == "push cam_a: Error opening output rtmps://r:1936/Ab12cd34Ef56?key=***&x=1: I/O error\n"


def test_audio_codec_asks_ffmpeg_for_opus_in_flv():
    class Done:
        def __init__(self, rc):
            self.returncode = rc
    seen = []
    def run(cmd, **_kw):
        seen.append(cmd)
        return Done(0)
    assert audio_codec("ff", run) == "opus"
    assert seen[0][0] == "ff" and "libopus" in seen[0] and seen[0][seen[0].index("-f", 6) + 1] == "flv"
    assert audio_codec("ff", lambda *_a, **_k: Done(1)) == "aac"      # ffmpeg before 8.0: Opus not allowed in FLV
    def missing(*_a, **_k):
        raise FileNotFoundError("ff")
    assert audio_codec("ff", missing) == "aac"


def test_pushers_start_restart_and_stop(tmp_path):
    s = CloudSettings(tmp_path / "cloud.json", "rtmps://relay.test:1936")
    s.links = {"cam_a": CloudLink("Ab12cd34Ef56", "k")}
    class FakePopen:
        def __init__(self, *_args, **_kwargs):
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def wait(self, _timeout=None):
            return self.returncode

        def kill(self):
            self.returncode = -9

    with patch("camgrid_hub.cloud.subprocess.Popen", FakePopen):
        p = Pushers(s, {"cam_a"}, "rtsp://127.0.0.1:8554", "ffmpeg", audio="aac")
        p.sync()
        assert p.status() == {"cam_a": "pushing"}
        first = p.procs["cam_a"][1]
        s.links["cam_a"].quality = "main"      # new target: old pusher killed, new one started
        p.sync()
        assert first.poll() is not None and p.procs["cam_a"][0][0] == "cam_a"
        p.procs["cam_a"][1].kill()
        p.procs["cam_a"][1].wait()
        p._tick()
        assert p.status() == {"cam_a": "retrying"} and p.procs["cam_a"][3] == 2.0
        del s.links["cam_a"]
        p.sync()
        assert p.status() == {}
        p.stop()


def test_cloud_api_never_returns_keys(cam, tmp_path):
    transport, _ = fake_go2rtc()
    cloud = CloudSettings(tmp_path / "cloud.json", "rtmps://relay.test:1936")
    class FakePushers:
        syncs = 0

        def sync(self):
            self.syncs += 1

        def status(self):
            return {"cam_127_0_0_1": "pushing"}
    pushers = FakePushers()
    app = create_app(sim_cameras(cam), "t", transport=transport, cloud=cloud, pushers=pushers)
    with TestClient(app) as http:
        assert http.get("/api/cloud").json() == {"relay": "rtmps://relay.test:1936", "cameras": {}}
        r = http.put("/api/cloud/cam_127_0_0_1", json={"stream_id": "Ab12cd34Ef56", "key": "secret-key-1"})
        assert r.status_code == 200 and r.json() == {"stream_id": "Ab12cd34Ef56", "quality": "sub", "enabled": True,
                                                     "has_key": True, "added": False, "removed": False}
        # blank key keeps the saved one for the same stream id
        r = http.put("/api/cloud/cam_127_0_0_1", json={"stream_id": "Ab12cd34Ef56", "quality": "main"})
        assert r.status_code == 200 and cloud.links["cam_127_0_0_1"].key == "secret-key-1"
        # a new stream id needs its own key
        assert http.put("/api/cloud/cam_127_0_0_1", json={"stream_id": "New2cd34Ef56"}).status_code == 400
        assert http.put("/api/cloud/nope", json={"stream_id": "Ab12cd34Ef56", "key": "k"}).status_code == 404
        listed = http.get("/api/cloud").json()
        assert listed["cameras"]["cam_127_0_0_1"]["status"] == "pushing"
        assert "secret-key-1" not in json.dumps(listed)
        assert "secret-key-1" not in json.dumps(http.get("/api/cameras").json())
        assert http.get("/go2rtc/api/config").status_code == 404
        assert json.loads(cloud.path.read_text())["cameras"]["cam_127_0_0_1"]["quality"] == "main"
        assert http.delete("/api/cloud/cam_127_0_0_1").json() == {"ok": True}
        assert cloud.links == {} and pushers.syncs == 3


def test_poll_demand_reads_send_and_treats_404_as_old_api():
    import io
    import urllib.error

    from camgrid_hub.cloud import poll_demand
    seen = []

    def urlopen(req, timeout):
        seen.append((req.full_url, req.get_header("Authorization"), timeout))
        return io.BytesIO(b'{"send": true, "why": "viewer"}')
    assert poll_demand("https://api.test/", "Ab12cd34Ef56", "k1", False, urlopen=urlopen) == {"send": True, "why": "viewer"}
    assert seen == [("https://api.test/api/streams/Ab12cd34Ef56/demand?wait=25&last=false", "Bearer k1", 40)]

    def gone(req, timeout):
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, None)
    assert poll_demand("https://api.test", "x", "k", None, urlopen=gone) == {"send": True, "why": None, "old_api": True}


def test_demand_watch_sends_at_once_and_stops_60s_after_the_last_viewer():
    from camgrid_hub.cloud import STOP_AFTER_S, DemandWatch
    now = [100.0]
    w = DemandWatch(lambda last: {"send": False}, clock=lambda: now[0])
    assert not w.wants()
    w.apply(False)
    assert not w.wants()                    # nobody watched yet: nothing to stop
    w.apply(True)
    assert w.wants()
    w.apply(False)
    now[0] += STOP_AFTER_S - 1
    assert w.wants()                        # grace period
    w.apply(True)                           # a viewer came back in time
    now[0] += 10
    assert w.wants() and w.off_at is None
    w.apply(False)
    now[0] += STOP_AFTER_S
    assert not w.wants()


def test_demand_watch_thread_passes_the_last_answer():
    import threading

    from camgrid_hub.cloud import DemandWatch
    answers, lasts, done = [{"send": False}, {"send": True}], [], threading.Event()

    def poll(last):
        lasts.append(last)
        if answers:
            return answers.pop(0)
        done.set()
        w.stopped.wait()
        raise RuntimeError("stopped")
    w = DemandWatch(poll).start()
    assert done.wait(5)
    assert lasts == [False, False, True] and w.wants()
    w.stop()


def test_pushers_push_only_while_watched(tmp_path):
    from camgrid_hub.cloud import WAITING, Demand
    s = CloudSettings(tmp_path / "cloud.json", "rtmps://relay.test:1936")
    s.links = {"cam_a": CloudLink("Ab12cd34Ef56", "k")}

    class FakePopen:
        def __init__(self, *_args, **_kwargs):
            self.returncode = None

        def poll(self):
            return self.returncode

        def terminate(self):
            self.returncode = 0

        def wait(self, _timeout=None):
            return self.returncode

    class FakeDemand(Demand):
        def __init__(self):
            super().__init__("https://api.test")
            self.on, self.synced = set(), {}

        def sync(self, links):
            self.synced = dict(links)

        def wants(self, cid):
            return cid in self.on
    d = FakeDemand()
    with patch("camgrid_hub.cloud.subprocess.Popen", FakePopen):
        p = Pushers(s, {"cam_a"}, "rtsp://127.0.0.1:8554", "ffmpeg", demand=d, audio="opus")
        p.sync()
        assert list(d.synced) == ["cam_a"] and p.procs == {} and p.status() == {"cam_a": WAITING}
        d.on.add("cam_a")
        p.sync()
        assert p.status() == {"cam_a": "pushing"}
        proc = p.procs["cam_a"][1]
        d.on.clear()
        p.sync()
        assert proc.poll() is not None and p.status() == {"cam_a": WAITING}
        p.stop()
