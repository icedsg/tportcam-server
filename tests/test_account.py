"""The cam server signs in once and adds its own cameras (account.py), against a small stand-in for the tport.stream API."""
import io
import json
import os
import urllib.error

import httpx
from fastapi.testclient import TestClient

from camgrid_hub.account import NO_CONNECTION, PLAN_FULL, SIGN_IN_AGAIN, Account, Registrar
from camgrid_hub.cloud import CloudLink, CloudSettings, Demand, DemandWatch, Pushers, poll_demand
from camgrid_hub.hub import HubCamera
from camgrid_hub.server import create_app


class Cloud:
    """Sign-in service + streams API."""

    def __init__(self, limit=5, relay="https://cam-in.tport.stream"):
        self.limit, self.relay, self.streams, self.devices = limit, relay, {}, set()
        self.made, self.down, self.ended, self.lose_answer = 0, False, False, False
        self.auth_headers = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        body = json.loads(req.content or b"null")
        path = req.url.path
        if self.down:
            raise httpx.ConnectError("down")
        if req.url.host == "api2.osec.one":
            self.auth_headers.append(req.headers.get("appcode"))
            if path == "/auth/verify-otp":
                return httpx.Response(200, json={"token": "session-1"}) if body["otp"] == "123456" else httpx.Response(401, json={})
            return httpx.Response(200, json={})
        if self.ended or req.headers.get("authorization") != "Bearer session-1":
            return httpx.Response(401, json={"detail": "Session expired"})
        if path == "/api/devices":
            self.devices.add(body["device_uuid"])
            return httpx.Response(200, json=body)
        if path == "/api/streams" and req.method == "GET":
            return httpx.Response(200, json=list(self.streams.values()))
        if path == "/api/streams":
            if len(self.streams) >= self.limit:
                return httpx.Response(409, json={"detail": "Your plan allows 1 cameras"})
            assert body["source"] == "hub" and body["device_uuid"] in self.devices
            self.made += 1
            sid = f"stream{self.made:06d}"
            self.streams[sid] = {"stream_id": sid, "name": body["name"], "device_uuid": body["device_uuid"], "shared": False,
                                 "relay_url": self.relay}
            if self.lose_answer:
                self.lose_answer = False
                raise httpx.ReadTimeout("lost")
            return httpx.Response(201, json={**self.streams[sid], "publish_key": f"key-{self.made}"})
        sid = path.split("/")[3]
        if sid not in self.streams:
            return httpx.Response(404, json={"detail": "No such stream"})
        if path.endswith("/key"):
            return httpx.Response(200, json={"stream_id": sid, "publish_key": "key-new", "relay_url": self.relay})
        assert req.method == "DELETE"
        del self.streams[sid]
        return httpx.Response(204)


def cam(n, name=None, uid=None):
    return HubCamera(id=f"cam_{n}", name=name or f"Camera {n}", ip=f"10.0.0.{n}", main="rtsp://c/main",
                     uid=f"urn:uuid:{n}" if uid is None else uid)


def make(tmp_path, api, cams, signed=True):
    account = Account(tmp_path / "account.json", transport=httpx.MockTransport(api))
    if signed and not account.signed_in:
        account.sign_in(" Me@Example.com ", "123456")
    cloud = CloudSettings(tmp_path / "cloud.json")
    return Registrar(account, cloud, cams, "Home")


def test_signed_in_server_adds_its_cameras_and_remembers_them(tmp_path):
    api = Cloud()
    silent = HubCamera(id="cam_9", name="No login", ip="10.0.0.9")          # no picture: nothing to send
    reg = make(tmp_path, api, [cam(1), cam(2), silent])
    assert reg.run_once() and reg.errors == {}
    assert set(reg.cloud.links) == {"cam_1", "cam_2"} and api.made == 2
    assert reg.cloud.links["cam_1"].account == "me@example.com"
    if os.name != "nt":
        assert os.stat(tmp_path / "account.json").st_mode & 0o777 == 0o600
    # home relay of the stream, not the default one
    assert reg.cloud.pushes({"cam_1"})["cam_1"] == ("cam_1_sub", "rtmps://cam-in.tport.stream:1936/stream000001?key=key-1")
    # after a restart: same streams and keys, nothing asked
    api.down = True
    again = make(tmp_path, api, [cam(1), cam(2)])
    assert again.account.signed_in and again.run_once() and again.cloud.links == reg.cloud.links
    # a chosen --relay wins
    assert CloudSettings(tmp_path / "cloud.json", "rtmp://own:1935").publish_url(reg.cloud.links["cam_1"]).startswith("rtmp://own:1935/")


def test_not_signed_in_adds_nothing(tmp_path):
    api = Cloud()
    reg = make(tmp_path, api, [cam(1)], signed=False)
    assert reg.run_once() and reg.cloud.links == {} and api.made == 0


def test_pasted_link_is_left_alone(tmp_path):
    (tmp_path / "cloud.json").write_text(json.dumps({"cameras": {"cam_1": {
        "stream_id": "Ab12cd34Ef56", "key": "k", "quality": "sub", "enabled": True}}}))     # file of an older version
    api = Cloud()
    reg = make(tmp_path, api, [cam(1), cam(2)])
    reg.run_once()
    assert reg.cloud.links["cam_1"].stream_id == "Ab12cd34Ef56" and api.made == 1
    assert "cam.tport.stream:1936/Ab12" in reg.cloud.pushes({"cam_1"})["cam_1"][1]
    reg.sign_out()
    assert set(reg.cloud.links) == {"cam_1"} and not reg.account.signed_in


def test_camera_on_a_new_address_keeps_its_stream(tmp_path):
    api = Cloud()
    make(tmp_path, api, [cam(1), cam(2)]).run_once()
    moved = cam(7, "Camera 1", uid="urn:uuid:1")
    reg = make(tmp_path, api, [moved, cam(2)])
    assert reg.run_once() and reg.cloud.links["cam_7"].stream_id == "stream000001" and "cam_1" not in reg.cloud.links
    assert api.made == 2 and CloudSettings(tmp_path / "cloud.json").links["cam_7"].key == "key-1"


def test_lost_answer_does_not_make_a_second_stream(tmp_path):
    api = Cloud()
    api.lose_answer = True
    reg = make(tmp_path, api, [cam(1)])
    assert not reg.run_once() and reg.errors == {"cam_1": NO_CONNECTION}
    assert reg.run_once() and reg.errors == {}
    assert api.made == 1 and reg.cloud.links["cam_1"].key == "key-new"


def test_two_cameras_with_one_name_never_swap_streams(tmp_path):
    api = Cloud()
    cams = [cam(1, "IPCAM"), cam(2, "IPCAM")]
    reg = make(tmp_path, api, cams)
    reg.run_once()
    assert [s["name"] for s in api.streams.values()] == ["IPCAM (10.0.0.1)", "IPCAM (10.0.0.2)"]
    before = {cid: l.stream_id for cid, l in reg.cloud.links.items()}
    reg.sign_out()
    reg = make(tmp_path, api, cams)
    reg.run_once()
    assert {cid: l.stream_id for cid, l in reg.cloud.links.items()} == before and api.made == 2


def test_full_plan_says_so_and_a_removed_camera_makes_room(tmp_path):
    api = Cloud(limit=1)
    cams = [cam(1), cam(2)]
    reg = make(tmp_path, api, cams)
    assert reg.run_once() and reg.errors == {"cam_2": PLAN_FULL} and set(reg.cloud.links) == {"cam_1"}
    reg.remove("cam_1")
    assert api.streams == {} and reg.cloud.links["cam_1"].removed and reg.cloud.pushes({"cam_1"}) == {}
    reg.add(cams[1])
    assert reg.errors == {} and set(reg.cloud.pushes({"cam_1", "cam_2"})) == {"cam_2"}
    again = make(tmp_path, api, cams)               # a restart doesn't bring the removed one back
    assert again.run_once() and again.errors == {} and api.made == 2


def test_ended_session_keeps_sending_and_asks_to_sign_in(tmp_path):
    api = Cloud()
    make(tmp_path, api, [cam(1)]).run_once()
    api.ended = True
    reg = make(tmp_path, api, [cam(1), cam(2)])
    assert reg.run_once() and reg.errors == {"cam_2": SIGN_IN_AGAIN}
    assert reg.account.public() == {"email": "me@example.com", "signed_in": False}
    assert set(reg.cloud.pushes({"cam_1", "cam_2"})) == {"cam_1"}


def test_web_api_sign_in_send_stop_remove(tmp_path):
    api = Cloud()
    cams = [cam(1)]
    reg = make(tmp_path, api, cams, signed=False)
    app = create_app(cams, "t", cloud=reg.cloud, registrar=reg)
    with TestClient(app) as http:
        assert http.get("/api/cloud").json()["account"] == {"email": "", "signed_in": False}
        assert http.post("/api/account/code", json={"email": "not an email"}).status_code == 422
        other = {"origin": "https://evil.example"}
        assert http.post("/api/account/code", json={"email": "me@example.com"}, headers=other).status_code == 403
        assert http.post("/api/account/code", json={"email": "me@example.com"}, headers={"origin": "http://testserver"}).json() == {"ok": True}
        assert api.auth_headers == ["https://tport.stream"]
        r = http.post("/api/account/signin", json={"email": "me@example.com", "code": "000000"})
        assert r.status_code == 400 and "code did not work" in r.json()["detail"]
        assert http.post("/api/account/signin", json={"email": "me@example.com", "code": "123456"}).json()["signed_in"]
        with reg.lock:
            reg.run_once()
        out = http.get("/api/cloud")
        assert out.json()["cameras"]["cam_1"]["added"] and "session-1" not in out.text and "key-1" not in out.text
        assert http.post("/api/account/signin", json={"email": "you@example.com", "code": "123456"}).status_code == 409
        # quality and stop keep what the server was given
        http.put("/api/cloud/cam_1", json={"stream_id": "stream000001", "quality": "main", "enabled": False})
        link = reg.cloud.links["cam_1"]
        assert not link.enabled and link.key == "key-1" and link.relay_url and link.account
        assert http.post("/api/cloud/cam_1/send").json()["enabled"] and api.made == 1
        assert http.post("/api/cloud/cam_1/remove").json() == {"ok": True} and api.streams == {}
        assert http.post("/api/cloud/cam_1/send").json()["stream_id"] == "stream000002"
        assert http.delete("/api/account").json() == {"ok": True} and reg.cloud.links == {}


def test_demand_asks_the_home_relay_and_notices_a_deleted_stream(tmp_path):
    asked = []

    def deleted(req, timeout):
        asked.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found", {}, io.BytesIO(b'{"detail":"No such stream"}'))
    assert poll_demand("https://a.test", "x", "k", None, urlopen=deleted) == {"send": False, "why": None, "gone": True}

    class Now(DemandWatch):
        def start(self):
            self.stopped.wait = lambda _s=None: False
            self._run()
            return self
    cloud = CloudSettings(tmp_path / "cloud.json")
    cloud.links = {"cam_1": CloudLink("stream000001", "k", relay_url="https://cam-in.tport.stream", account="me@example.com")}
    demand = Demand(poll=lambda api, sid, key, last: poll_demand(api, sid, key, last, urlopen=deleted))
    import camgrid_hub.cloud as c
    real, c.DemandWatch = c.DemandWatch, Now
    try:
        p = Pushers(cloud, {"cam_1"}, "rtsp://127.0.0.1:8554", "ffmpeg", demand=demand, audio="aac")
        p.sync()
        p.sync()
    finally:
        c.DemandWatch = real
    assert asked[-1].startswith("https://cam-in.tport.stream/api/streams/stream000001/demand") and len(asked) == 3
    assert CloudSettings(cloud.path).links["cam_1"].removed and demand.watches == {}


def test_missing_ffmpeg_does_not_stop_the_loop(tmp_path, capsys):
    cloud = CloudSettings(tmp_path / "cloud.json")
    cloud.links = {"cam_1": CloudLink("stream000001", "k")}
    p = Pushers(cloud, {"cam_1"}, "rtsp://127.0.0.1:8554", "no-such-ffmpeg", audio="aac")
    p.sync()
    assert p.status() == {"cam_1": "retrying"} and not p.can_send() and "can't start" in capsys.readouterr().out
