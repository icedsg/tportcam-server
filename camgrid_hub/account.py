"""Signed in to tport.stream: the cam server adds its own cameras to the account, so nobody copies ids or keys.

Sign in once with an email code on the cam server's web page. `Registrar` then asks the API for a stream per camera
(POST /api/streams), and cloud.json keeps the stream id, publish key and home relay, so after a restart the cameras
send again without asking. The session is needed only to add or remove cameras: when it ends, cameras already added
keep sending on their own keys.

`<data>/account.json` (mode 600) holds the email, the session and this server's device id; the web API never returns
the session."""
from __future__ import annotations

import json
import threading
import uuid
from pathlib import Path
from typing import Callable

import httpx

from .cloud import API, CloudLink, CloudSettings, write_private

AUTH = "https://api2.osec.one"
APPCODE = "https://tport.stream"
RETRY_S = (15.0, 60.0, 300.0)               # no connection while adding cameras: try again after these, last one repeats
PLAN_FULL = ("Your plan has no room for another camera. Remove one here or in the app, or change your plan at "
             "tport.stream/cam, then press Send.")
SIGN_IN_AGAIN = "Sign in again to add this camera."
NO_CONNECTION = "Can't reach tport.stream. Trying again soon."


class AccountError(Exception):
    """`str(e)` is shown to the user; `status` is the HTTP answer behind it (0 = no connection)."""

    def __init__(self, message: str, status: int = 0):
        super().__init__(message)
        self.status = status


class Account:
    def __init__(self, path: Path, api: str = "", transport: httpx.BaseTransport | None = None):
        self.path, self.api = path, (api or API).rstrip("/")
        self.http = httpx.Client(timeout=20, transport=transport, headers={"User-Agent": "tportcam-server"})
        raw = json.loads(path.read_text() or "{}") if path.exists() else {}
        self.email: str = raw.get("email", "")
        self.token: str = raw.get("token", "")
        self.device: str = raw.get("device") or uuid.uuid4().hex

    @property
    def signed_in(self) -> bool:
        return bool(self.token)

    def public(self) -> dict:
        return {"email": self.email, "signed_in": self.signed_in}

    def save(self) -> None:
        write_private(self.path, {"email": self.email, "token": self.token, "device": self.device})

    def _auth(self, path: str, body: dict | None = None, cookie: str = "") -> httpx.Response:
        try:
            return self.http.post(f"{AUTH}{path}", json=body, headers={
                "appcode": APPCODE, "Origin": APPCODE, **({"Cookie": cookie} if cookie else {})})
        except httpx.HTTPError:
            raise AccountError("Can't reach the sign-in service. Check this computer's internet connection.")

    def request_code(self, email: str) -> None:
        r = self._auth("/auth/request-otp", {"email": email.strip().lower()})
        if r.status_code != 200:
            raise AccountError("The code could not be sent. Check the email address and try again.", r.status_code)

    def sign_in(self, email: str, code: str) -> None:
        email = email.strip().lower()
        r = self._auth("/auth/verify-otp", {"email": email, "otp": code.strip()})
        try:
            token = r.json().get("token") if r.status_code == 200 else None
        except (ValueError, AttributeError):
            token = None
        if not isinstance(token, str) or not token:
            raise AccountError("That code did not work. Check it, or ask for a new one.", r.status_code)
        self.email, self.token = email, token
        self.save()

    def sign_out(self) -> None:
        token, self.email, self.token = self.token, "", ""
        self.save()
        if token:
            try:
                self._auth("/auth/logout", cookie=f"session={token}")
            except AccountError:
                pass                        # signed out here anyway

    def call(self, method: str, path: str, body: dict | None = None):
        try:
            r = self.http.request(method, f"{self.api}{path}", json=body, headers={"Authorization": f"Bearer {self.token}"})
        except httpx.HTTPError:
            raise AccountError(NO_CONNECTION)
        if r.status_code == 401:
            self.token = ""                 # ended: keep the email so the page can say who to sign in as
            self.save()
            raise AccountError(SIGN_IN_AGAIN, 401)
        if r.status_code >= 400:
            raise AccountError(PLAN_FULL if r.status_code == 409 else NO_CONNECTION if r.status_code >= 500
                               else f"tport.stream refused this ({r.status_code}).", r.status_code)
        return r.json() if r.content else None


class Registrar:
    """Gives every camera with a picture its stream. `kick()` starts a pass on a thread (at start and after sign-in) and
    keeps trying while tport.stream can't be reached. A camera that already has a link is left alone, also when it was
    stopped here or removed from the account: only Send brings those back."""

    def __init__(self, account: Account, cloud: CloudSettings, cameras: list, name: str,
                 changed: Callable[[], None] = lambda: None):
        self.account, self.cloud, self.name, self.changed = account, cloud, name, changed
        self.cameras = [c for c in cameras if c.main]
        self.errors: dict[str, str] = {}
        self.lock = threading.RLock()       # one change of the links at a time (passes, Send, Remove, sign-out)
        self.passes = 0                     # a newer kick() or stop() ends the thread of an older one
        self.wake = threading.Condition()
        if cloud.adopt(self.cameras):
            cloud.save()

    def kick(self) -> None:
        self.stop()
        if self.account.signed_in:
            threading.Thread(target=self._run, args=(self.passes,), daemon=True).start()

    def stop(self) -> None:
        with self.wake:
            self.passes += 1
            self.wake.notify_all()

    def _run(self, mine: int) -> None:
        tries = 0
        while self.passes == mine and not self.run_once():
            with self.wake:
                self.wake.wait_for(lambda: self.passes != mine, RETRY_S[min(tries, len(RETRY_S) - 1)])
            tries += 1

    def run_once(self) -> bool:
        """One pass over the cameras without a link. False = no connection, worth another try."""
        with self.lock:
            todo = [c for c in self.cameras if c.id not in self.cloud.links]
            self.errors = {}
            if not todo or not self.account.signed_in:
                return True
            try:
                spare = self._spare()
                for c in todo:
                    try:
                        self._add(c, spare)
                    except AccountError as e:
                        if e.status in (0, 401) or e.status >= 500:
                            raise
                        self.errors[c.id] = str(e)
            except AccountError as e:
                self.errors.update({c.id: str(e) for c in todo if c.id not in self.cloud.links and c.id not in self.errors})
                return not (e.status == 0 or e.status >= 500)
            return True

    def add(self, cam) -> None:
        """Send on one camera: turns a stopped link on again, else adds the camera. Raises AccountError."""
        with self.lock:
            link = self.cloud.links.get(cam.id)
            if link and not link.removed:
                link.enabled = True
                self.cloud.save()
                self.changed()
                return
            if not self.account.signed_in:
                raise AccountError(SIGN_IN_AGAIN, 401)
            self._add(cam, self._spare())
            self.errors.pop(cam.id, None)

    def remove(self, cam_id: str) -> None:
        """Takes the camera (and its cloud recordings) off the account. The link stays, marked removed, so the next
        start doesn't add it again."""
        with self.lock:
            link = self.cloud.links[cam_id]
            if not link.removed:
                try:
                    self.account.call("DELETE", f"/api/streams/{link.stream_id}")
                except AccountError as e:
                    if e.status != 404:
                        raise AccountError("Sign in again to remove this camera." if e.status == 401 else str(e), e.status)
                link.removed, link.enabled, link.key = True, False, ""
                self.cloud.save()
                self.changed()

    def sign_out(self) -> None:
        """Forgets the account and the cameras it added (they stop sending); links pasted by hand stay."""
        with self.lock:
            self.account.sign_out()
            self.cloud.links = {cid: l for cid, l in self.cloud.links.items() if not l.account}
            self.cloud.save()
            self.errors = {}
            self.changed()

    def _spare(self) -> dict[str, list[dict]]:
        """Registers this server, then: its streams that no camera here uses, by name (an answer that got lost on the
        way, or a sign-out and back in)."""
        self.account.call("POST", "/api/devices", {"device_uuid": self.account.device, "name": self.name[:80], "kind": "hub"})
        used = {l.stream_id for l in self.cloud.links.values()}
        spare: dict[str, list[dict]] = {}
        for s in self.account.call("GET", "/api/streams"):
            if s.get("device_uuid") == self.account.device and not s.get("shared") and s["stream_id"] not in used:
                spare.setdefault(s["name"], []).append(s)
        return spare

    def _name(self, cam) -> str:
        """The camera's own name; cameras of one model often share it, so those get their address too."""
        name = cam.name.strip()[:60].strip() or cam.ip
        return f"{name} ({cam.ip})" if sum(c.name.strip() == cam.name.strip() for c in self.cameras) > 1 else name

    def _add(self, cam, spare: dict[str, list[dict]]) -> None:
        name = self._name(cam)
        if len(spare.get(name, [])) == 1:
            s = self.account.call("POST", f"/api/streams/{spare.pop(name)[0]['stream_id']}/key")
        else:
            s = self.account.call("POST", "/api/streams", {"name": name, "source": "hub", "device_uuid": self.account.device})
        self.cloud.links[cam.id] = CloudLink(s["stream_id"], s["publish_key"], relay_url=s.get("relay_url") or "",
                                             uid=cam.uid, account=self.account.email)
        self.cloud.save()
        self.changed()
