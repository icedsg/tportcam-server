"""Build the download kits from the git tree:
  dist/tportcam-server-linux.tar.gz   source + install.sh (Raspberry Pi OS / Debian / Ubuntu)
  dist/tportcam-server-windows.zip    source + run.bat (makes .venv, fetches go2rtc.exe on first run)
Usage: python scripts/make_release.py [--out dist] | --version"""
import argparse
import io
import re
import subprocess
import tarfile
import time
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOP = "tportcam-server"
SKIP = (".github/", "packaging/", ".gitignore", ".gitattributes")


def version() -> str:
    return re.search(r'^version\s*=\s*"([^"]+)"', (ROOT / "pyproject.toml").read_text(), re.M).group(1)


def tracked() -> list[str]:
    out = subprocess.run(["git", "ls-files", "-z"], cwd=ROOT, check=True, capture_output=True).stdout
    return sorted(p for p in out.decode().split("\0") if p and not p.startswith(SKIP))


def data(path: str, crlf: bool = False) -> bytes:
    b = (ROOT / path).read_bytes()
    if crlf:
        b = b.replace(b"\r\n", b"\n").replace(b"\n", b"\r\n")
    return b


def linux(files: list[str], out: Path, stamp: int) -> Path:
    dest = out / "tportcam-server-linux.tar.gz"
    with tarfile.open(dest, "w:gz") as tar:
        for p in files:
            b = data(p)
            info = tarfile.TarInfo(f"{TOP}/{p}")
            info.size, info.mtime = len(b), stamp
            info.mode = 0o755 if p.endswith(".sh") else 0o644
            tar.addfile(info, io.BytesIO(b))
    return dest


def windows(files: list[str], out: Path, stamp: int) -> Path:
    dest = out / "tportcam-server-windows.zip"
    when = time.gmtime(stamp)[:6]
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as z:
        for p in files:
            z.writestr(zipfile.ZipInfo(f"{TOP}/{p}", when), data(p))
        z.writestr(zipfile.ZipInfo(f"{TOP}/run.bat", when), data("packaging/run.bat", crlf=True))
    return dest


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="dist")
    ap.add_argument("--version", action="store_true", help="print the version and stop")
    a = ap.parse_args()
    if a.version:
        print(version())
        return
    out = (ROOT / a.out) if not Path(a.out).is_absolute() else Path(a.out)
    out.mkdir(parents=True, exist_ok=True)
    stamp = int(subprocess.run(["git", "log", "-1", "--format=%ct"], cwd=ROOT, check=True,
                               capture_output=True, text=True).stdout.strip() or time.time())
    files = tracked()
    for f in (linux(files, out, stamp), windows(files, out, stamp)):
        print(f"{f.name}: {f.stat().st_size} bytes, {len(files)} files")
    v = version()
    (out / "NOTES.md").write_text(
        f"tport stream cam server {v}\n\n"
        "- **Linux** (Raspberry Pi OS 64-bit, Debian, Ubuntu): download `tportcam-server-linux.tar.gz`, then\n"
        "  `tar -xzf tportcam-server-linux.tar.gz && cd tportcam-server && sudo ./install.sh`\n"
        "- **Windows**: download `tportcam-server-windows.zip`, unzip it and double-click `run.bat`"
        " (needs Python 3.11+; the first run fetches go2rtc).\n")


if __name__ == "__main__":
    main()
