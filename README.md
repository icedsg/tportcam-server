# tport stream cam server for Python

Open-source camera server for a Raspberry Pi or any computer on the same LAN as your cameras: finds every ONVIF
camera by WS-Discovery, reads their RTSP stream URIs and re-streams them through go2rtc to a web grid (React/Vite)
and the tport cam app. Sign in once on its web page and it also adds your cameras to your
[tport.stream](https://tport.stream) account so you can watch them away from home. MIT licence ([LICENSE](LICENSE)); no
keys in the repo.

The Python package and the Pi service keep their earlier names (`camgrid_hub`, `camgrid-hub.service`,
`/etc/camgrid`), so existing installs upgrade in place; `tportcam-server` and `camgrid_hub` are the same command. This is the tport stream cam server for Python: use it on an old laptop or Raspberry Pi to bring cameras to the tport stream app.

## Downloads
- **Linux** (Raspberry Pi OS 64-bit, Debian, Ubuntu):
  [tportcam-server-linux.tar.gz](https://github.com/icedsg/tportcam-server/releases/latest/download/tportcam-server-linux.tar.gz),
  then `tar -xzf tportcam-server-linux.tar.gz && cd tportcam-server && sudo ./install.sh` (see Raspberry Pi install below).
- **Windows**:
  [tportcam-server-windows.zip](https://github.com/icedsg/tportcam-server/releases/latest/download/tportcam-server-windows.zip):
  unzip it and double-click `run.bat`. Needs Python 3.11+ from python.org; the first run makes `.venv` and downloads
  go2rtc into `bin\`. Install ffmpeg (`winget install ffmpeg`) for Send to tport.stream. `run.bat serve --user admin
  --password ...` passes options; the web grid is at http://localhost:8780/.

A tag `v*` builds both kits (`scripts/make_release.py`) and publishes them with the release workflow in `.github/workflows/`.

## Setup (any computer: Linux, macOS, Windows)
Needs Python 3.11+, [go2rtc](https://github.com/AlexxIT/go2rtc) (on PATH, `GO2RTC_BIN` or `--go2rtc`) and ffmpeg
for Send to tport.stream. On a Pi, use the installer below instead.
```
python -m venv venv
venv/bin/pip install -e ".[dev]"          # Windows: venv\Scripts\pip
tportcam-server serve --user admin --password ...
```
then open http://localhost:8780/.

## Discover
```
camgrid_hub discover                              # multicast probe to 239.255.255.250:3702, 3 s
camgrid_hub discover --target 192.168.1.64        # unicast probe (multicast blocked); repeatable
camgrid_hub discover --user admin --password ...  # also GetDeviceInformation, GetProfiles, GetStreamUri
camgrid_hub discover --json
```
Credentials can come from `CAMGRID_USER` / `CAMGRID_PASSWORD` instead of flags.

ONVIF calls send a WS-Security UsernameToken (PasswordDigest); if a camera answers 401 with an HTTP Digest
challenge, the request is retried with HTTP Digest too. The camera clock must be within a few minutes of the hub's
for UsernameToken auth (ONVIF rule).

## Serve (re-stream + web app)
```
camgrid_hub serve --user admin --password ...     # needs go2rtc: on PATH, GO2RTC_BIN or --go2rtc
```
Discovers the cameras, writes `data/go2rtc.yaml` (per camera `cam_<ip>` = main stream, `cam_<ip>_sub` = sub stream,
credentials inside the RTSP URLs), starts go2rtc, serves the hub on port 8780 and announces it by mDNS as
`_camgrid._tcp` (TXT `api=/api/cameras`).

| Port | What |
|---|---|
| 8780 | hub: web app `/` + `/assets/`, `GET /api/hub`, `GET /api/cameras`, `GET /api/cameras/<id>/snapshot`, `/go2rtc/api/{webrtc,frame.jpeg,stream.m3u8,hls/...}` |
| 1984 | go2rtc API, **127.0.0.1 only** (its /api/streams would show camera passwords); clients use the /go2rtc proxy |
| 8554 | RTSP re-streams `rtsp://<hub>:8554/cam_<ip>` and `..._sub` |
| 8555 | WebRTC media (TCP/UDP) |

`/api/cameras` never returns credentials. WebRTC: POST `{"type":"offer","sdp":...}` to the camera's `webrtc` URL,
the answer comes back as `{"type":"answer","sdp":...}` (the web app does this, with reconnect on drop).

## Send to tport.stream
Cam server web app → Settings → **Watch away from home**: type the email of your tport.stream account, then the code
it gets. The cam server adds every camera it has a picture from to that account by itself and remembers each one's
stream id, publish key and relay, so there is nothing to copy and cameras send again after a restart. New cameras are
added at the next start. Watch them in the app or at https://tport.stream/console.

- **Stop** pauses a camera, **Send** starts it again. **Remove** deletes it from the account with its cloud recordings;
  it is not added again until you press Send. A camera removed in the app shows as removed here too.
- Plan full: the camera says so. Remove another one or change the plan, then press Send.
- The sign-in ends after a while. Cameras already added keep sending; sign in again to add or remove cameras.
- **Sign out** forgets the account and the cameras it added here; the same cameras are picked up again at the next sign-in.
- A camera that gets a new IP address keeps its stream (matched by its ONVIF address or `--rtsp` name).
- Quality: 720p or less (the sub stream, the default) or full quality, if your plan has it (free is capped at 720p).

The hub runs one ffmpeg per camera (video copied, no re-encode) from go2rtc's local RTSP to
the camera's own relay, `rtmps://<relay>:1936/<stream id>?key=...`, restarting it after 2-60 s if it drops.
Camera sound, if any, goes as Opus 48 kHz (enhanced RTMP) so the app hears it over WebRTC and HLS; this needs
ffmpeg 8.0 or later with libopus (the hub checks at start and logs `cloud audio: opus`). An older ffmpeg sends AAC,
which only the HLS fallback plays; point the hub at a newer one with `--ffmpeg PATH` or `FFMPEG_BIN`.

Streams only while watched: per linked camera the hub long-polls `https://<relay>/api/streams/<id>/demand`
with the publish key (one call about every 25 s while nobody watches) and starts that camera's ffmpeg only when
someone watches it (or the plan records), stopping it 60 s after the last viewer leaves. Status `waiting for a viewer`
= linked, nothing sent. `--always-send` pushes all the time; other API: `--api https://host` or `TPORTCAM_API`.
A push whose camera read or relay write stalls for 5 s ends and starts again after 2 s (then 4, 8, ... up to 60 s);
the log shows `push <camera>: started / stopped / ffmpeg exited (...)` and ffmpeg's errors, never the key.

- Camera links are kept in `<data>/cloud.json`, the sign-in in `<data>/account.json` (both mode 600). `GET /api/cloud` lists stream id, quality and status
  (`pushing` / `retrying` / `waiting for a viewer`), never the key; `PUT /api/cloud/<camera id>` `{"stream_id", "key", "quality"}` (blank key
  keeps the saved one for the same id) links a stream made elsewhere; `DELETE /api/cloud/<camera id>` forgets a link.
  `POST /api/account/code` `{"email"}`, `POST /api/account/signin` `{"email", "code"}`, `DELETE /api/account` sign in and
  out without the page; `POST /api/cloud/<camera id>/send` and `/remove`.
- `--transcode`: send H.264 (libx264, ~800 kbit/s) instead of copying. Needed for cameras that stream H.265 or send
  packets without timestamps (ffmpeg's FLV muxer stops with "Packet is missing PTS"); costs some CPU per camera.
- Cameras without ONVIF, or ONVIF that can't be reached: `serve --rtsp "Name=rtsp://host/main[,rtsp://host/sub]"`
  (repeatable; `--user`/`--password` are added to URLs without a login; no multicast probe unless `--target` is given).
- Other relay: `--relay rtmp://host:1935` or `TPORTCAM_RELAY`.
- go2rtc's own `publish` isn't used: MediaMTX can't decode go2rtc 1.9.15's RTMP output.

Try it without a camera (go2rtc + ffmpeg installed):
```
venv/bin/python scripts/sim_camera.py         # prints the probe port
camgrid_hub serve --target 127.0.0.1:<port> --user admin --password secret --go2rtc-config scripts/sim_go2rtc.yaml
```
then open http://localhost:8780/ (test pattern via ffmpeg: 640x360 in the grid, 1280x720 full screen).

## Raspberry Pi install
Tested setup: Raspberry Pi 4 or 5, **Raspberry Pi OS Lite (64-bit)**, wired Ethernet or Wi-Fi on the cameras' LAN.

1. Flash with Raspberry Pi Imager: device = your Pi, OS = Raspberry Pi OS (other) > Raspberry Pi OS Lite (64-bit).
   In "Edit settings": hostname (e.g. `camhub`), user + password, Wi-Fi (skip if wired), and on the Services tab
   enable SSH. Write, put the card in the Pi, power on, wait about a minute.
2. Copy this repo to the Pi and run the installer (as root):
   ```
   ssh <user>@camhub.local
   git clone https://github.com/icedsg/tportcam-server.git
   cd tportcam-server
   sudo ./install.sh --user <camera user> --password '<camera password>' --name "Home hub"
   ```
   Without `--user` it asks for the camera login (blank = find cameras only). `--dry-run` prints every step and
   changes nothing.
3. Open `http://camhub.local:8780/` (or the IP it prints). The tport cam app finds the hub by mDNS.

What it installs:

| Where | What |
|---|---|
| `/usr/local/bin/go2rtc` | go2rtc v1.9.15 for the CPU (arm64 / arm / amd64); `GO2RTC_VERSION=x.y.z ./install.sh` to change |
| `/opt/camgrid_hub` | hub code + venv (`/opt/camgrid_hub/venv/bin/camgrid_hub`) |
| `/etc/camgrid/hub.env` | `CAMGRID_USER`, `CAMGRID_PASSWORD`, `CAMGRID_NAME`; mode 640 root:camgrid; kept on re-runs unless `--user/--password/--name` are given |
| `/var/lib/camgrid` | generated `go2rtc.yaml` (camera passwords inside RTSP URLs), mode 700, user `camgrid`; also `cloud.json` and `account.json` (tport.stream keys and sign-in) |
| `camgrid-hub.service` | systemd unit ([systemd/camgrid-hub.service](systemd/camgrid-hub.service)), runs as `camgrid`, restarts on failure, starts at boot |

Day to day: `journalctl -u camgrid-hub -f` (logs), `sudo systemctl restart camgrid-hub` (picks up new cameras: they
are found once at start), `git pull && sudo ./install.sh` (upgrade). Uninstall: `sudo systemctl disable --now
camgrid-hub; sudo rm -rf /opt/camgrid_hub /var/lib/camgrid /etc/camgrid /etc/systemd/system/camgrid-hub.service
/usr/local/bin/go2rtc; sudo userdel camgrid`.

Same steps work on any Debian/Ubuntu box (amd64/arm64). Checked in a Debian bookworm arm64 container (qemu): packages, go2rtc arm64, venv, hub.env, unit file, hub start as `camgrid` (`/api/hub`, grid page, go2rtc API
on 127.0.0.1:1984), re-run keeps hub.env. Not yet checked on real Pi hardware or with systemd actually running.

## Tests
```
venv/bin/python -m pytest
```
`tests/onvif_sim.py` is a simulated camera: a WS-Discovery responder on a local UDP port and a SOAP device/media
service (GetDeviceInformation, GetCapabilities, GetProfiles, GetStreamUri, GetSnapshotUri) with either
UsernameToken or HTTP Digest auth. Tests probe it by unicast on 127.0.0.1, so they don't need multicast.

## Web app
`web/` is a React + Vite app: Grid (1-4 columns, sub stream per tile, tap for the main stream full screen, Esc
closes), Cameras (snapshot, IP, model, RTSP URL or the camera's error), Settings (grid quality, names on tiles; kept
in the browser). The build goes into `camgrid_hub/web/` and is committed, so a Pi install needs no Node.
```
cd web && npm install && npm run build      # type check + build into ../camgrid_hub/web
npm run dev                                 # dev server; proxies /api and /go2rtc to HUB_URL (default 127.0.0.1:8780)
```
Rebuild and commit `camgrid_hub/web/` after any change under `web/src/`.

## Layout
- `camgrid_hub/discovery.py`: Probe message, ProbeMatches parser, `discover()`
- `camgrid_hub/onvif.py`: minimal SOAP client (no WSDLs)
- `camgrid_hub/cli.py`: `camgrid_hub discover`, `camgrid_hub serve`
- `camgrid_hub/hub.py`: cameras -> go2rtc config, go2rtc process
- `camgrid_hub/server.py`: FastAPI hub API, go2rtc proxy, serves the built web app
- `web/src/`: React web app (`App.tsx` tabs, `Player.tsx` WebRTC with reconnect, `settings.ts`)
- `camgrid_hub/cloud.py`: pushes to tport.stream while someone watches; `camgrid_hub/account.py`: sign-in, adds the cameras
- `camgrid_hub/mdns.py`: `_camgrid._tcp` announce
- `install.sh` + `systemd/camgrid-hub.service`: Raspberry Pi / Debian install

## Licence
MIT, see [LICENSE](LICENSE). Bundles nothing from go2rtc or ffmpeg; the installer downloads go2rtc (MIT) from its
GitHub releases.
