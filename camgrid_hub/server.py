"""Hub HTTP API (port 8780): camera list, snapshots, a go2rtc proxy for WebRTC/HLS, and the web app (web/ built from web/src by Vite)."""
from __future__ import annotations

from contextlib import asynccontextmanager
from importlib.resources import files
from urllib.parse import urlsplit

import httpx
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from .account import AccountError, Registrar
from .cloud import CloudLink, CloudSettings, Pushers, validate
from .hub import GO2RTC_API, GO2RTC_RTSP, HubCamera

HUB_PORT = 8780
# go2rtc endpoints clients may use; /api/streams and /api/config stay hidden (they hold camera passwords)
PROXY_ALLOWED = ("webrtc", "frame.jpeg", "stream.m3u8", "hls/")
WEB = files("camgrid_hub").joinpath("web")


class CloudIn(BaseModel):
    stream_id: str
    key: str = ""           # blank = keep the saved key (changing quality or turning it off)
    quality: str = "sub"
    enabled: bool = True


class CodeIn(BaseModel):
    email: str = Field(min_length=3, max_length=200, pattern=r"^\s*[^\s@]+@[^\s@]+\.[^\s@]+\s*$")


class SignIn(CodeIn):
    code: str = Field(min_length=4, max_length=12)


def same_site(request: Request) -> None:
    """Changes come from this server's own page (or a script), never from another website open in the browser."""
    origin = request.headers.get("origin")
    if origin and urlsplit(origin).netloc != request.headers.get("host"):
        raise HTTPException(403, "open the cam server's own page to change this")


def create_app(cameras: list[HubCamera], hub_name: str = "tport stream cam server",
               go2rtc_url: str = f"http://127.0.0.1:{GO2RTC_API}",
               transport: httpx.AsyncBaseTransport | None = None,
               cloud: CloudSettings | None = None, pushers: Pushers | None = None,
               registrar: Registrar | None = None) -> FastAPI:
    client = httpx.AsyncClient(base_url=go2rtc_url, timeout=15, transport=transport)

    @asynccontextmanager
    async def lifespan(_app):
        yield
        await client.aclose()

    app = FastAPI(title="tport stream cam server", docs_url=None, redoc_url=None, lifespan=lifespan)
    app.state.cameras = cameras

    def find(cam_id: str) -> HubCamera:
        for c in app.state.cameras:
            if c.id == cam_id:
                return c
        raise HTTPException(404, "no such camera")

    def urls(request: Request, src: str) -> dict:
        host = request.url.hostname
        base = str(request.base_url).rstrip("/")
        return {"webrtc": f"{base}/go2rtc/api/webrtc?src={src}",
                "hls": f"{base}/go2rtc/api/stream.m3u8?src={src}",
                "rtsp": f"rtsp://{host}:{GO2RTC_RTSP}/{src}"}

    @app.get("/api/hub")
    def hub():
        return {"name": hub_name, "cameras": len(app.state.cameras), "api": 1}

    @app.get("/api/cameras")
    def cameras_list(request: Request):
        out = []
        for c in app.state.cameras:
            item = c.public()
            if c.main:
                item["snapshot"] = f"{str(request.base_url).rstrip('/')}/api/cameras/{c.id}/snapshot"
                item["main"] = urls(request, c.id)
                item["sub"] = urls(request, f"{c.id}_sub")
            out.append(item)
        return {"hub": hub_name, "cameras": out}

    @app.get("/api/cameras/{cam_id}/snapshot")
    async def snapshot(cam_id: str):
        c = find(cam_id)
        r = await client.get("/api/frame.jpeg", params={"src": f"{c.id}_sub"})
        if r.status_code != 200:
            raise HTTPException(502, "no frame from camera")
        return Response(r.content, media_type="image/jpeg", headers={"Cache-Control": "no-store"})

    @app.api_route("/go2rtc/api/{path:path}", methods=["GET", "POST"])
    async def go2rtc_proxy(path: str, request: Request):
        if not path.startswith(PROXY_ALLOWED) or ".." in path:
            raise HTTPException(404)
        r = await client.request(request.method, f"/api/{path}", params=request.query_params,
                                 content=await request.body(),
                                 headers={k: v for k, v in request.headers.items() if k.lower() == "content-type"})
        keep = {k: v for k, v in r.headers.items() if k.lower() in ("content-type", "cache-control")}
        return Response(r.content, status_code=r.status_code, headers=keep)

    # Send to tport.stream: keys go in, never come back out; each change restarts that camera's pusher
    @app.get("/api/cloud")
    def cloud_list():
        if not cloud:
            return {"relay": "", "cameras": {}}
        status = pushers.status() if pushers else {}
        out = {"relay": cloud.relay, "cameras": {cid: {**l.public(), "status": status.get(cid, "off")}
                                                 for cid, l in list(cloud.links.items())}}
        if registrar:
            out |= {"account": registrar.account.public(), "errors": dict(registrar.errors),
                    "can_send": pushers.can_send() if pushers else True}
        return out

    def signed() -> Registrar:
        if not registrar:
            raise HTTPException(404, "cloud settings off")
        return registrar

    def ask(fn, *args):
        try:
            return fn(*args)
        except AccountError as e:
            raise HTTPException(502 if e.status == 0 or e.status >= 500 else 400, str(e))

    # The account: the session stays on this server. Signing in adds every camera that has a picture.
    @app.post("/api/account/code", dependencies=[Depends(same_site)])
    def account_code(body: CodeIn):
        ask(signed().account.request_code, body.email)
        return {"ok": True}

    @app.post("/api/account/signin", dependencies=[Depends(same_site)])
    def account_signin(body: SignIn):
        reg = signed()
        with reg.lock:
            others = {l.account for l in cloud.links.values() if l.account} - {body.email.strip().lower()}
            if reg.account.signed_in or others:
                raise HTTPException(409, f"This cam server is signed in as {reg.account.email or others.pop()}. Sign out first.")
            ask(reg.account.sign_in, body.email, body.code)
        reg.kick()
        return reg.account.public()

    @app.delete("/api/account", dependencies=[Depends(same_site)])
    def account_signout():
        signed().sign_out()
        return {"ok": True}

    @app.post("/api/cloud/{cam_id}/send", dependencies=[Depends(same_site)])
    def cloud_send(cam_id: str):
        ask(signed().add, find(cam_id))
        return cloud.links[cam_id].public()

    @app.post("/api/cloud/{cam_id}/remove", dependencies=[Depends(same_site)])
    def cloud_remove(cam_id: str):
        reg = signed()
        if cam_id not in cloud.links or not cloud.links[cam_id].account:
            raise HTTPException(404, "not a camera this server added")
        ask(reg.remove, cam_id)
        return {"ok": True}

    @app.put("/api/cloud/{cam_id}", dependencies=[Depends(same_site)])
    def cloud_set(cam_id: str, body: CloudIn):
        if not cloud:
            raise HTTPException(404, "cloud settings off")
        find(cam_id)
        old = cloud.links.get(cam_id)
        key = body.key.strip() or (old.key if old and old.stream_id == body.stream_id.strip() else "")
        err = validate(body.stream_id.strip(), key, body.quality)
        if err:
            raise HTTPException(400, err)
        if old and old.stream_id == body.stream_id.strip():
            old.key, old.quality, old.enabled = key, body.quality, body.enabled
        else:
            cloud.links[cam_id] = CloudLink(body.stream_id.strip(), key, body.quality, body.enabled, uid=find(cam_id).uid)
        cloud.save()
        if pushers:
            pushers.sync()
        return cloud.links[cam_id].public()

    @app.delete("/api/cloud/{cam_id}", dependencies=[Depends(same_site)])
    def cloud_delete(cam_id: str):
        if not cloud:
            raise HTTPException(404, "cloud settings off")
        if cloud.links.pop(cam_id, None):
            cloud.save()
            if pushers:
                pushers.sync()
        return {"ok": True}

    # hashed file names, so assets can be cached; index.html is small and always fresh
    app.mount("/assets", StaticFiles(directory=str(WEB.joinpath("assets"))), name="assets")

    @app.get("/", response_class=HTMLResponse)
    def web():
        return HTMLResponse(WEB.joinpath("index.html").read_text(encoding="utf-8"), headers={"Cache-Control": "no-cache"})

    return app
