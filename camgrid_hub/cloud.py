"""Send to tport.stream: per camera, a stream id + publish key + home relay. The cam server gets them from the API
itself once someone signed in (account.py); `PUT /api/cloud/<camera>` still takes an id and key made elsewhere.
The hub runs one `ffmpeg` per linked camera: go2rtc's local RTSP re-stream -> RTMPS on the relay
(`relay_url` of the stream, port 1936), key as `?key=` (the relay's auth hook reads it). Video is copied unless `--transcode` is
set; optional camera audio is encoded as Opus 48 kHz (enhanced RTMP, so WebRTC viewers hear it) when this
ffmpeg can put Opus into FLV (ffmpeg 8.0 and later), else as AAC, which only HLS viewers get. go2rtc's own
`publish` is not used: MediaMTX can't decode its RTMP output (go2rtc 1.9.15, "unable to decode AVCC").

Streams only while watched: per linked camera the hub long-polls `GET <api>/api/streams/<id>/demand` with
the publish key (one call about every 25 s while nobody watches) and runs its ffmpeg only while someone watches (or
the plan records), stopping it 60 s after the last viewer. An API without that endpoint (404) = push all the time;
a 404 "No such stream" = the camera was removed from the account, so its link is marked removed and nothing is sent.

Keys live only in `<data>/cloud.json` (mode 600), the ffmpeg command line and the demand calls' Authorization header;
the hub API never returns them."""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit

RELAY = "rtmps://cam.tport.stream:1936"
API = "https://cam.tport.stream"            # tportcam_api: streams, demand long-poll
DEMAND_WAIT_S = 25                          # the API holds a demand call this long when nothing changes
STOP_AFTER_S = 60.0                         # keep pushing this long after the last viewer leaves
OLD_API_RECHECK_S = 600.0                   # an API without the demand endpoint: push, ask again after this
WAITING = "waiting for a viewer"
STREAM_ID = re.compile(r"^[A-Za-z0-9_-]{6,64}$")
QUALITIES = ("sub", "main")     # sub = the camera's 720p-or-less stream (free plan); main only if the plan allows it


@dataclass
class CloudLink:
    stream_id: str
    key: str
    quality: str = "sub"
    enabled: bool = True
    relay_url: str = ""     # https base of the stream's home relay ('' = the default one)
    uid: str = ""           # HubCamera.uid, so a camera that comes back on another IP keeps its stream
    account: str = ""       # email of the account this server added it to ('' = id and key pasted by hand)
    removed: bool = False   # gone from the account: nothing is sent and it isn't added again by itself

    def public(self) -> dict:
        return {"stream_id": self.stream_id, "quality": self.quality, "enabled": self.enabled, "has_key": bool(self.key),
                "added": bool(self.account), "removed": self.removed}


_writing = threading.Lock()


def write_private(path: Path, data: dict) -> None:
    """JSON with secrets inside: mode 600, replaced in one step."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    with _writing:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(data, f, indent=2)
        os.replace(tmp, path)


def validate(stream_id: str, key: str, quality: str) -> str:
    """'' when fine, else the reason (shown to the user)."""
    if not STREAM_ID.match(stream_id or ""):
        return "stream id: letters, digits, - or _ (as tport.stream gave it)"
    if not key or len(key) > 200 or any(c.isspace() for c in key):
        return "publish key: the one that came with the stream id (no spaces)"
    if quality not in QUALITIES:
        return "quality: sub or main"
    return ""


class CloudSettings:
    def __init__(self, path: Path, relay: str = ""):
        self.path = path
        chosen = relay or os.environ.get("TPORTCAM_RELAY", "")
        self.relay, self.relay_fixed = (chosen or RELAY).rstrip("/"), bool(chosen)
        self.links: dict[str, CloudLink] = {}
        if path.exists():
            raw = json.loads(path.read_text() or "{}")
            self.links = {cid: CloudLink(**v) for cid, v in raw.get("cameras", {}).items()}

    def save(self) -> None:
        write_private(self.path, {"cameras": {cid: asdict(l) for cid, l in list(self.links.items())}})

    def adopt(self, cameras: list) -> bool:
        """Camera ids come from the IP address. A camera seen before (same `uid`) on a new address takes its old link
        along. True when something changed."""
        here, changed = {c.id for c in cameras}, False
        uids = [c.uid for c in cameras]
        for c in cameras:
            if not c.uid or uids.count(c.uid) > 1:
                continue
            if c.id in self.links and not self.links[c.id].uid:
                self.links[c.id].uid, changed = c.uid, True
            elif c.id not in self.links:
                old = [cid for cid, l in self.links.items() if l.uid == c.uid and cid not in here]
                if len(old) == 1:
                    self.links[c.id], changed = self.links.pop(old[0]), True
        return changed

    def publish_url(self, link: CloudLink) -> str:
        host = urlsplit(link.relay_url).hostname
        relay = f"rtmps://{host}:1936" if host and not self.relay_fixed else self.relay
        return f"{relay}/{link.stream_id}?key={quote(link.key, safe='')}"

    def pushes(self, camera_ids: set[str]) -> dict[str, tuple[str, str]]:
        """camera id -> (go2rtc source stream `<id>_sub` or `<id>`, relay URL), for enabled links the hub has."""
        return {cid: (cid if l.quality == "main" else f"{cid}_sub", self.publish_url(l))
                for cid, l in list(self.links.items()) if l.enabled and not l.removed and cid in camera_ids}


# --transcode: H.264 for cameras whose stream can't go into RTMP as is (H.265, or packets without timestamps).
# A fixed 15 fps / one-second GOP keeps the relay's low-latency output regular.  Copy-mode pushes deliberately
# do not receive these encoder settings: their camera-provided timing and codec are passed through unchanged.
H264_ARGS = ["-c:v", "libx264", "-r", "15", "-fps_mode", "cfr", "-g", "15", "-keyint_min", "15",
             "-sc_threshold", "0", "-bf", "0", "-preset", "veryfast", "-tune", "zerolatency",
             "-pix_fmt", "yuv420p", "-b:v", "800k", "-maxrate", "1000k", "-bufsize", "2000k"]


# Audio: Opus is the only codec both WebRTC (WHEP) and the relay's HLS play; AAC is the fallback for older ffmpeg.
AUDIO_ARGS = {"opus": ["-c:a", "libopus", "-ar", "48000", "-b:a", "64k"], "aac": ["-c:a", "aac", "-b:a", "96k"]}
# A stalled camera read or relay write ends ffmpeg after this long (microseconds) so the pusher reconnects; without it
# a push whose network dropped sat on the dead socket for minutes while the hub counted it as pushing.
IO_TIMEOUT_US = "5000000"
DETECT_FAILS = 3                            # detection crashed this often: plain ffmpeg for a while
DETECT_RETRY_S = 600.0                      # after this the plain push is ended and detection tried again
NET_EXIT = 4                                # detect.py: the camera or the relay went away
NET_QUICK_S = 30.0                          # ...but one that never got going counts as detection failing
FIRST_RETRY_S = 2.0                         # a pusher that exits is started again after 2 s, 4 s, ... up to 60 s


def audio_codec(ffmpeg: str, run=subprocess.run) -> str:
    """'opus' when this ffmpeg has libopus and its FLV muxer takes Opus (enhanced RTMP, ffmpeg 8.0+), else 'aac'."""
    try:
        r = run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
                 "-t", "0.1", *AUDIO_ARGS["opus"], "-f", "flv", "-y", os.devnull],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return "aac"
    return "opus" if r.returncode == 0 else "aac"


def ffmpeg_args(ffmpeg: str, rtsp_base: str, src: str, url: str, transcode: bool = False, audio: str = "opus") -> list[str]:
    stamps = ["-use_wallclock_as_timestamps", "1"] if transcode else []
    return [ffmpeg, "-hide_banner", "-loglevel", "error", *stamps, "-rtsp_transport", "tcp", "-timeout", IO_TIMEOUT_US,
            "-i", f"{rtsp_base}/{src}", "-map", "0:v:0", "-map", "0:a:0?", *(H264_ARGS if transcode else ["-c:v", "copy"]),
            *AUDIO_ARGS[audio], "-rw_timeout", IO_TIMEOUT_US, "-f", "flv", url]


def detect_args(rtsp_base: str, src: str, url: str) -> list[str]:
    return [sys.executable, "-m", "camgrid_hub.detect", f"{rtsp_base}/{src}", url]


def _log(cid: str, msg: str) -> None:
    """One pusher line in the hub's journal, publish keys removed."""
    print(f"push {cid}: " + re.sub(r"key=[^&\s]+", "key=***", msg), flush=True)


def _log_stderr(cid: str, p: subprocess.Popen) -> None:
    for line in getattr(p, "stderr", None) or ():
        if line.strip():
            _log(cid, line.strip())


def poll_demand(api: str, stream_id: str, key: str, last: bool | None, wait: int = DEMAND_WAIT_S,
                urlopen=urllib.request.urlopen) -> dict:
    """One long-poll: {"send": bool, "why": str | None}; `gone` when the stream was deleted, `old_api` when the
    endpoint isn't there (404). Raises on other failures (no connection, key refused)."""
    url = f"{api.rstrip('/')}/api/streams/{stream_id}/demand?wait={wait}" + ("" if last is None else f"&last={str(last).lower()}")
    req = urllib.request.Request(url, headers={"Authorization": f"Bearer {key}"})
    try:
        with urlopen(req, timeout=wait + 15) as r:
            body = json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        if e.code == 404:
            if b"No such stream" in (e.read() if e.fp else b""):
                return {"send": False, "why": None, "gone": True}
            return {"send": True, "why": None, "old_api": True}
        raise
    if not isinstance(body.get("send"), bool):
        raise ValueError("unexpected demand answer")
    return {"send": body["send"], "why": body.get("why")}


class DemandWatch:
    """One camera's demand long-poll on a thread until stop(). `wants()` is true from the first `send: true` until
    STOP_AFTER_S after the next `send: false`."""

    def __init__(self, poll: Callable[[bool | None], dict], clock: Callable[[], float] = time.monotonic):
        self.poll, self.clock = poll, clock
        self.last: bool | None = False      # the API's last answer (not `wants()`: they differ in the grace period);
                                            # False at first: nothing is sent yet, so a "send" comes back at once
        self.sending = False
        self.off_at: float | None = None
        self.gone = False                   # the API says twice in a row that there is no such stream
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> "DemandWatch":
        self.thread = threading.Thread(target=self._run, daemon=True)
        self.thread.start()
        return self

    def apply(self, send: bool) -> None:
        if send:
            self.sending, self.off_at = True, None
        elif self.sending and self.off_at is None:
            self.off_at = self.clock() + STOP_AFTER_S

    def wants(self) -> bool:
        if self.off_at is not None and self.clock() >= self.off_at:
            self.sending, self.off_at = False, None
        return self.sending

    def _run(self) -> None:
        fails = missing = 0
        while not self.stopped.is_set():
            try:
                d = self.poll(self.last)
            except Exception as e:  # no connection, key refused, relay API down: try again in 5-60 s
                if not fails:
                    print(f"tport.stream: can't ask whether someone watches ({e}), trying again", flush=True)
                self.stopped.wait(min(60.0, 5.0 * 2 ** fails))
                fails += 1
                continue
            fails = 0
            missing = missing + 1 if d.get("gone") else 0
            if missing > 1:
                self.gone = True
                return
            self.last = d["send"]
            self.apply(d["send"])
            if missing:
                self.stopped.wait(5.0)
            if d.get("old_api"):
                self.stopped.wait(OLD_API_RECHECK_S)

    def stop(self) -> None:
        self.stopped.set()


class Demand:
    """A DemandWatch per linked camera, kept in step with the cloud links by `sync()`."""

    def __init__(self, api: str = "", poll=poll_demand, clock: Callable[[], float] = time.monotonic):
        chosen = api or os.environ.get("TPORTCAM_API", "")
        self.api, self.api_fixed = (chosen or API).rstrip("/"), bool(chosen)
        self._poll, self.clock = poll, clock
        self.watches: dict[str, tuple[tuple[str, str, str], DemandWatch]] = {}

    def sync(self, links: dict[str, CloudLink]) -> None:
        # the home relay's own API: it alone sees who is watching there
        want = {cid: (l.stream_id, l.key, self.api if self.api_fixed or not l.relay_url else l.relay_url.rstrip("/"))
                for cid, l in links.items()}
        for cid in list(self.watches):
            if self.watches[cid][0] != want.get(cid):
                self.watches.pop(cid)[1].stop()
        for cid, (sid, key, api) in want.items():
            if cid not in self.watches:
                poll = (lambda last, sid=sid, key=key, api=api: self._poll(api, sid, key, last))
                self.watches[cid] = ((sid, key, api), DemandWatch(poll, self.clock).start())

    def wants(self, cid: str) -> bool:
        w = self.watches.get(cid)
        return bool(w and w[1].wants())

    def gone(self, stream_id: str) -> bool:
        return any(t[0] == stream_id and w.gone for t, w in list(self.watches.values()))

    def stop(self) -> None:
        for _, w in self.watches.values():
            w.stop()
        self.watches.clear()


class Pushers:
    """Keeps one ffmpeg per camera in `pushes` running; a pusher that exits is started again after 2 s, 4 s, ...
    up to 60 s (relay down, key refused, camera gone). `sync()` after every settings change. With `demand` a camera
    is pushed only while someone watches it; the loop re-checks every second. `audio` '' = ask ffmpeg (`audio_codec`)."""

    def __init__(self, cloud: CloudSettings, camera_ids: set[str], rtsp_base: str, ffmpeg: str = "",
                 transcode: bool = False, demand: Demand | None = None, audio: str = "", detect: bool = False):
        self.cloud, self.camera_ids, self.rtsp_base, self.transcode = cloud, camera_ids, rtsp_base, transcode
        self.demand = demand
        self.detect, self.detect_fails, self.detect_off = detect, {}, {}
        self.ffmpeg = ffmpeg or shutil.which("ffmpeg") or "ffmpeg"
        self.audio = audio or audio_codec(self.ffmpeg)
        self.procs: dict[str, tuple[tuple[str, str], subprocess.Popen | None, float, float]] = {}
        self.lock = threading.Lock()
        self.syncing = threading.Lock()     # sync() comes from the loop, the web API and the registrar
        self.stopped = threading.Event()
        self.thread: threading.Thread | None = None

    def start(self) -> "Pushers":
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        return self

    def _detecting(self, cid: str) -> bool:
        return self.detect and time.monotonic() >= self.detect_off.get(cid, 0.0)

    def can_send(self) -> bool:
        return bool(shutil.which(self.ffmpeg))

    def status(self) -> dict[str, str]:
        with self.lock:
            st = {cid: ("pushing" if p and p.poll() is None else "retrying") for cid, (_, p, _, _) in self.procs.items()}
        if self.demand:
            st.update({cid: WAITING for cid in self.cloud.pushes(self.camera_ids) if cid not in st})
        return st

    def sync(self) -> None:
        with self.syncing:
            self._sync()
        self._tick()

    def _sync(self) -> None:
        want = self.cloud.pushes(self.camera_ids)
        if self.demand:
            gone = [l for cid, l in list(self.cloud.links.items()) if cid in want and self.demand.gone(l.stream_id)]
            if gone:                        # deleted in the app: stop asking, and don't add it again by itself
                for l in gone:
                    l.removed, l.enabled, l.key = True, False, ""
                self.cloud.save()
                want = self.cloud.pushes(self.camera_ids)
            self.demand.sync({cid: l for cid, l in list(self.cloud.links.items()) if cid in want})
            want = {cid: t for cid, t in want.items() if self.demand.wants(cid)}
        with self.lock:
            for cid in list(self.procs):
                if self.procs[cid][0] != want.get(cid):
                    _kill(self.procs.pop(cid)[1])
                    _log(cid, "stopped")
            for cid, target in want.items():
                if cid not in self.procs:
                    self.procs[cid] = (target, None, 0.0, 0.0)   # started by _tick()

    def _tick(self) -> None:
        now = time.monotonic()
        with self.lock:
            for cid, (target, p, next_at, backoff) in list(self.procs.items()):
                if p and p.poll() is None:
                    if cid in self.detect_off and self._detecting(cid):
                        # the fallback's time is up: a healthy plain push never exits by itself
                        del self.detect_off[cid]
                        _kill(p)
                        self.procs[cid] = (target, None, now, backoff)
                        _log(cid, "detection back on")
                    continue
                if p:   # exited: wait before the next try; a run that lasted a minute resets the wait
                    ran = now - next_at
                    backoff = FIRST_RETRY_S if ran > 60 else min(max(backoff * 2, FIRST_RETRY_S), 60.0)
                    self.procs[cid] = (target, None, now + backoff, backoff)
                    if self.detect and p.args[1:3] == ["-m", "camgrid_hub.detect"]:
                        # NET_EXIT / 0 = the camera or the line went away, not detection's doing, unless it never
                        # got going: the relay refusing detect.py alone (TLS) must still fall back to ffmpeg
                        if p.poll() not in (0, NET_EXIT) or ran < NET_QUICK_S:
                            n = 1 if ran > 600 else self.detect_fails.get(cid, 0) + 1
                            self.detect_fails[cid] = n % DETECT_FAILS
                            if n >= DETECT_FAILS:
                                self.detect_off[cid] = now + DETECT_RETRY_S
                        if not self._detecting(cid):
                            _log(cid, "detection keeps failing: sending without it")
                    _log(cid, f"ffmpeg exited ({p.poll()}) after {ran:.0f} s, next try in {backoff:.0f} s")
                    continue
                if now >= next_at:
                    args = detect_args(self.rtsp_base, *target) if self._detecting(cid) else ffmpeg_args(
                        self.ffmpeg, self.rtsp_base, *target, transcode=self.transcode or self.detect, audio=self.audio)
                    try:
                        p = subprocess.Popen(args,
                                             stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                             text=True, errors="replace")
                    except OSError as e:    # no ffmpeg here: the loop must live on for the other cameras
                        self.procs[cid] = (target, None, now + 60.0, backoff)
                        _log(cid, f"can't start {args[0]}: {e.strerror}")
                        continue
                    threading.Thread(target=_log_stderr, args=(cid, p), daemon=True).start()
                    self.procs[cid] = (target, p, now, backoff)
                    _log(cid, "started")

    def _loop(self) -> None:
        while not self.stopped.wait(1.0):
            self.sync() if self.demand else self._tick()

    def stop(self) -> None:
        self.stopped.set()
        if self.demand:
            self.demand.stop()
        with self.lock:
            for _, p, _, _ in self.procs.values():
                _kill(p)
            self.procs.clear()


def _kill(p: subprocess.Popen | None) -> None:
    if p and p.poll() is None:
        p.terminate()
        try:
            p.wait(5)
        except subprocess.TimeoutExpired:
            p.kill()
