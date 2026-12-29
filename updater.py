"""Updates from GitHub releases, and updates of the YouTube downloader."""
import hashlib
import json
import re
import subprocess
import sys
import tempfile
import threading
import time
import urllib.request
from pathlib import Path

from library import HOME

ROOT = Path(__file__).resolve().parent
INSTALLED = (ROOT.parent / "unins000.exe").exists()
ASSET = "KaraokeSetup.exe"
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

try:
    APP = json.loads((ROOT / "app.json").read_text("utf-8-sig"))
except (OSError, ValueError):
    APP = {}
VERSION = APP.get("version", "0.0.0")
REPO = APP.get("repo", "")
API = APP.get("updateApi") or "https://api.github.com"

state = {"version": VERSION, "configured": bool(REPO), "state": "idle", "latest": "", "available": False,
         "progress": 0, "error": ""}
on_quit = None  # set by desktop.py: closes the window so the installer can replace the files
_release: dict = {}
_lock = threading.Lock()


def numbers(version: str) -> tuple:
    return tuple(int(n) for n in re.findall(r"\d+", version)[:3])


def get(url: str, timeout=20):
    return urllib.request.urlopen(
        urllib.request.Request(url, headers={"User-Agent": "karaoke-updater", "Accept": "*/*"}), timeout=timeout)


def check():
    if not REPO or state["state"] in ("download", "install"):
        return state
    state.update(state="checking", error="")
    try:
        with get(f"{API}/repos/{REPO}/releases/latest") as res:
            release = json.load(res)
        asset = next((a for a in release.get("assets", []) if a["name"] == ASSET), None)
        latest = release["tag_name"].lstrip("vV")
        _release.clear()
        if asset:
            _release.update(asset)
        state.update(state="idle", latest=latest,
                     available=bool(asset) and numbers(latest) > numbers(VERSION))
    except Exception as e:
        missing = getattr(e, "code", None) == 404
        state.update(state="idle", error="ยังไม่มีไฟล์อัปเดตบน GitHub" if missing else "ตรวจหาอัปเดตไม่ได้")
    return state


def install():
    """Download the new installer, verify it, start it and quit."""
    with _lock:
        if not state["available"] or state["state"] in ("download", "install"):
            return
        state.update(state="download", progress=0, error="")
    try:
        if not INSTALLED:
            raise RuntimeError("อัปเดตได้เฉพาะโปรแกรมที่ติดตั้งแล้ว")
        kind, _, expected = (_release.get("digest") or "").partition(":")
        if kind != "sha256" or not expected:
            raise RuntimeError("ไฟล์อัปเดตไม่มีรหัสตรวจสอบ จึงไม่ติดตั้ง")
        folder = Path(tempfile.mkdtemp(prefix="karaoke-update-"))
        path, digest, got = folder / ASSET, hashlib.sha256(), 0
        with get(_release["browser_download_url"], 60) as res, open(path, "wb") as out:
            while block := res.read(1 << 16):
                out.write(block)
                digest.update(block)
                got += len(block)
                state["progress"] = round(got / max(_release.get("size") or got, 1), 3)
        if digest.hexdigest() != expected.lower():
            path.unlink()
            raise RuntimeError("ไฟล์อัปเดตไม่ตรงกับต้นฉบับ จึงไม่ติดตั้ง")
        state["state"] = "install"
        subprocess.Popen([str(path), "/SILENT", "/SP-", "/NORESTART", "/UPDATE", f"/DIR={ROOT.parent}"],
                         creationflags=NO_WINDOW)
        time.sleep(1)  # let the page show the last status
        if on_quit:
            on_quit()
    except Exception as e:
        print(f"update: {e}", file=sys.stderr)
        state.update(state="idle", error=f"อัปเดตไม่สำเร็จ: {e}")


def update_downloader() -> str:
    """YouTube changes often; this refreshes yt-dlp without waiting for an app release."""
    done = subprocess.run(
        [str(HOME / "uv" / "uv.exe"), "pip", "install", "--no-cache", "--python", str(Path(sys.executable).with_name("python.exe")),
         "--upgrade", "yt-dlp[default]"],
        capture_output=True, text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW, timeout=300)
    if done.returncode:
        raise RuntimeError(done.stderr[-300:])
    return "เปิดโปรแกรมใหม่เพื่อใช้ตัวโหลดเวอร์ชันล่าสุด" if "+ yt-dlp" in done.stderr else "ตัวโหลด YouTube เป็นเวอร์ชันล่าสุดแล้ว"
