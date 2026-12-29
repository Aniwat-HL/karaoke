"""Karaoke server: search YouTube, remove vocals with Demucs, fetch timed lyrics."""
import copy
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import webbrowser
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("TORCH_HOME", str(Path.home() / ".karaoke" / "models"))

import imageio_ffmpeg
import numpy as np
import uvicorn
import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.middleware.trustedhost import TrustedHostMiddleware

import updater
from library import HOME, FolderError, Library

ROOT = Path(__file__).resolve().parent
library_store = Library()
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
PORT = 8765
# The installer puts Deno beside Python on computers without Node.js.
DENO = Path(sys.executable).with_name("deno.exe")
JS_RUNTIMES = {"node": {}, "deno": {"path": str(DENO)} if DENO.exists() else {}}
SAMPLE_RATE = 44100
MAX_SECONDS = 15 * 60
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

app = FastAPI()
app.add_middleware(TrustedHostMiddleware, allowed_hosts=["localhost", "127.0.0.1"])


@app.middleware("http")
async def same_origin_only(request: Request, call_next):
    """Other websites open in the browser must not be able to drive this server."""
    origin = request.headers.get("origin")
    if origin and urllib.parse.urlsplit(origin).netloc != request.headers.get("host"):
        return JSONResponse({"detail": "cross-origin request refused"}, 403)
    return await call_next(request)


# ---------- storage ----------

meta_lock = threading.Lock()


def song_dir(video_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
        raise HTTPException(400, "รหัสวิดีโอไม่ถูกต้อง")
    return library_store.folder / video_id


def refuse_while_moving():
    if library_store.moving:
        raise HTTPException(409, "กำลังย้ายโฟลเดอร์เพลง รอให้เสร็จก่อน")


def read_meta(video_id: str):
    path = song_dir(video_id) / "meta.json"
    return json.loads(path.read_text("utf-8")) if path.exists() else None


def write_meta(meta: dict):
    path = song_dir(meta["id"]) / "meta.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(path)


# ---------- lyrics (lrclib.net) ----------

NOISE = re.compile(
    r"official|music\s*video|lyrics?|video|audio|karaoke|\bm/?v\b|\bhd\b|\b4k\b|เนื้อเพลง|คาราโอเกะ", re.I)


def clean_title(title: str) -> str:
    title = re.sub(r"[\(\[【「].*?[\)\]】」]", " ", title)
    title = NOISE.sub(" ", title)
    return re.sub(r"\s+", " ", title).strip(" -|:")


def squash(text: str) -> str:
    # Keep combining marks: Thai vowels and tone marks are not matched by \w.
    return re.sub(r"[\s\-_|:,.!?'\"’()\[\]&/]+", "", text).lower()


def lrclib_search(query: str) -> list:
    url = "https://lrclib.net/api/search?" + urllib.parse.urlencode({"q": query})
    req = urllib.request.Request(url, headers={"User-Agent": "local-karaoke/1.0"})
    with urllib.request.urlopen(req, timeout=20) as res:
        rows = json.load(res)
    return [{
        "title": r.get("trackName") or "",
        "artist": r.get("artistName") or "",
        "duration": r.get("duration") or 0,
        "synced": bool(r.get("syncedLyrics")),
        "text": r.get("syncedLyrics") or r.get("plainLyrics") or "",
    } for r in rows if r.get("syncedLyrics") or r.get("plainLyrics")]


def find_lyrics(title: str, channel: str, duration: float) -> str:
    """Only auto-pick a timed result whose name and length both match the video."""
    cleaned = clean_title(title)
    parts = [p.strip() for p in re.split(r"\s[-–|]\s|[|:]", cleaned) if p.strip()]
    queries = [cleaned, *(f"{p} {channel}" for p in parts), *parts]
    haystack = squash(title + channel)
    for query in list(dict.fromkeys(queries))[:6]:
        try:
            rows = lrclib_search(query)
        except (OSError, ValueError):
            continue
        good = [r for r in rows if r["synced"] and squash(r["title"])
                and squash(r["title"]) in haystack
                and squash(r["artist"]) in haystack
                and abs(r["duration"] - duration) <= 10]
        if good:
            return min(good, key=lambda r: abs(r["duration"] - duration))["text"]
    return ""


# ---------- vocal removal ----------

gpu = threading.Lock()  # held for one batch at a time, so a song someone is waiting for can cut in
urgent: set = set()
_model = None


def load_model():
    """Returns (model, device). Call with the gpu lock held."""
    global _model
    if _model is None:
        import torch
        from demucs.pretrained import get_model
        device = "cuda" if torch.cuda.is_available() else "cpu"
        _model = get_model("htdemucs").models[0].to(device).eval(), device
    return _model


def warm_up():
    """Load the model and start CUDA before the first song needs them."""
    import torch
    with gpu, torch.inference_mode():
        model, device = load_model()
        with torch.autocast("cuda", torch.float16, enabled=device == "cuda"):
            model(torch.zeros(1, 2, int(model.segment * SAMPLE_RATE), device=device))


def separate(video_id: str, mix: np.ndarray, emit):
    """Split mix (float32, 2 x samples) in order, calling emit(start, vocals) as each stretch is final.

    Same overlap-add as demucs.apply.apply_model, but results are handed over while it runs.
    """
    import torch
    from demucs.apply import TensorChunk, center_trim

    wav = torch.from_numpy(mix)
    ref = wav.mean(0)
    mean, std = ref.mean(), ref.std() + 1e-8
    wav = ((wav - mean) / std)[None]
    length = wav.shape[-1]

    with gpu:
        model, device = load_model()
    segment = int(model.segment * SAMPLE_RATE)
    stride = int(segment * 0.75)
    weight = torch.cat([torch.arange(1, segment // 2 + 1),
                        torch.arange(segment - segment // 2, 0, -1)]).float()
    weight /= weight.max()
    vocal_index = model.sources.index("vocals")
    total = torch.zeros(2, length)
    weights = torch.zeros(length)
    offsets = list(range(0, length, stride))

    done = 0
    while done < len(offsets):
        # The first piece goes alone so that playback can begin as early as possible.
        size = 1 if done == 0 or device == "cpu" else 4
        batch = offsets[done:done + size]
        while urgent and video_id not in urgent:
            time.sleep(0.05)
        chunks = [TensorChunk(wav, o, segment) for o in batch]
        x = torch.cat([c.padded(segment) for c in chunks])
        with gpu, torch.inference_mode(), torch.autocast("cuda", torch.float16, enabled=device == "cuda"):
            out = model(x.to(device))[:, vocal_index].float().cpu()
        for o, piece in zip(batch, out):
            n = min(segment, length - o)
            total[:, o:o + n] += weight[:n] * center_trim(piece, n)
            weights[o:o + n] += weight[:n]
        done += len(batch)
        start, end = batch[0], offsets[done] if done < len(offsets) else length
        emit(start, (total[:, start:end] / weights[start:end] * std + mean).numpy())


def ffmpeg(args, data=None) -> bytes:
    proc = subprocess.run([FFMPEG, "-v", "error", "-y", *args], input=data,
                          capture_output=True, creationflags=NO_WINDOW)
    if proc.returncode:
        raise RuntimeError(proc.stderr.decode("utf-8", "replace")[-400:])
    return proc.stdout


def encode(pcm: np.ndarray, path: Path):
    ffmpeg(["-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "2", "-i", "-",
            "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart", str(path)], pcm.tobytes())


# ---------- YouTube ----------

INFO_SECONDS = 20 * 60  # media links inside the info expire, so do not keep it for long
infos: dict = {}
infos_lock = threading.Lock()
info_pool = ThreadPoolExecutor(3)


def ydl(**extra):
    return yt_dlp.YoutubeDL({
        "quiet": True, "no_warnings": True, "noprogress": True, "noplaylist": True,
        "ffmpeg_location": FFMPEG, "js_runtimes": JS_RUNTIMES, **extra})


def extract(video_id: str) -> dict:
    with ydl() as y:
        return y.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)


def request_info(video_id: str, fresh=False):
    """YouTube holds a file back for some seconds after its info is read, so reading early saves time."""
    with infos_lock:
        for key in [k for k, (at, _) in infos.items() if time.time() - at > INFO_SECONDS]:
            del infos[key]
        entry = infos.get(video_id)
        if fresh or not entry or (entry[1].done() and entry[1].exception()):
            entry = infos[video_id] = (time.time(), info_pool.submit(extract, video_id))
        return entry[1]


def download(video_id: str, folder: Path, **options) -> Path:
    for attempt in range(2):
        info = request_info(video_id, fresh=attempt > 0).result()
        if info.get("is_live") or (info.get("duration") or 0) > MAX_SECONDS:
            raise ValueError("เพลงยาวเกิน 15 นาที หรือเป็นไลฟ์สด")
        try:
            with ydl(outtmpl=str(folder / "media.%(ext)s"), **options) as y:
                y.process_ie_result(copy.deepcopy(info), download=True)
            return next(p for p in folder.glob("media.*") if p.suffix != ".part")
        except yt_dlp.utils.DownloadError:
            if attempt:
                raise


def explain(error: Exception) -> str:
    message = re.sub(r"\x1b\[[0-9;]*m", "", str(error)) or type(error).__name__
    if "not a bot" in message or "429" in message:
        return "YouTube ไม่ให้โหลดชั่วคราว รอสักพักแล้วลองใหม่"
    return message[:400]


def progress_hook(report):
    def hook(d):
        total = d.get("total_bytes") or d.get("total_bytes_estimate")
        if total:
            report(round(d.get("downloaded_bytes", 0) / total, 3))
    return hook


# ---------- jobs ----------

jobs: dict = {}
video_jobs: dict = {}
jobs_lock = threading.Lock()
urgent_pool = ThreadPoolExecutor(3)
video_pool = ThreadPoolExecutor(2)  # separate, so a song is singable before its video arrives
lyrics_pool = ThreadPoolExecutor(2)


def fetch_video(video_id: str):
    """Download the picture only; the page plays it muted under the separated audio."""
    job = video_jobs[video_id]
    try:
        with tempfile.TemporaryDirectory(prefix="karaoke-") as tmp:
            source = download(
                video_id, Path(tmp),
                format="bestvideo[height<=720][ext=mp4][vcodec^=avc1]/bestvideo[height<=720][ext=mp4]"
                       "/best[height<=720][ext=mp4]",
                progress_hooks=[progress_hook(lambda p: job.update(progress=p))])
            target = song_dir(video_id)
            target.mkdir(exist_ok=True)
            part = target / "video.part"
            shutil.move(source, part)
            part.replace(target / "video.mp4")
        job.update(state="done", progress=1)
    except Exception as e:
        print(f"[{video_id}] video: {e}", file=sys.stderr)
        job.update(state="error", error=explain(e))


def request_video(video_id: str) -> dict:
    if (song_dir(video_id) / "video.mp4").exists():
        return {"state": "done", "progress": 1}
    if library_store.moving:
        return {"state": "error", "error": "กำลังย้ายโฟลเดอร์เพลง"}
    with jobs_lock:
        job = video_jobs.get(video_id)
        if not job or job["state"] != "download":
            job = video_jobs[video_id] = {"state": "download", "progress": 0}
            video_pool.submit(fetch_video, video_id)
    return job


def add_lyrics(job: dict):
    song = job["song"]
    try:
        text = find_lyrics(song["title"], song["channel"], song["duration"])
        with meta_lock:
            if not job["edited"]:
                song["lyrics"] = text
    finally:
        job["lyricsDone"] = True


def claim(video_id: str) -> dict | None:
    """Create the job unless one is already running; None means someone else has it."""
    with jobs_lock:
        job = jobs.get(video_id)
        if library_store.moving or (job and job["state"] not in ("error", "done")):
            return None
        job = jobs[video_id] = {"state": "download", "progress": 0, "song": None, "pcm": None,
                                "ready": 0, "lyricsDone": False, "edited": False}
        return job


def process(video_id: str, job: dict):
    try:
        info = request_info(video_id).result()
        artist = ", ".join(info.get("artists") or []) or info.get("artist") or info.get("channel") or ""
        job["song"] = {"id": video_id, "title": info.get("title") or video_id,
                       "channel": re.sub(r"\s*-\s*Topic$", "", artist),
                       "duration": info.get("duration") or 0, "lyrics": "", "offset": 0}
        with tempfile.TemporaryDirectory(prefix="karaoke-") as tmp:
            lyrics = lyrics_pool.submit(add_lyrics, job)
            request_video(video_id)
            source = download(video_id, Path(tmp), format="bestaudio/best",
                              progress_hooks=[progress_hook(lambda p: job.update(progress=p))])
            raw = ffmpeg(["-i", str(source), "-vn", "-f", "f32le", "-ac", "2",
                          "-ar", str(SAMPLE_RATE), "-"])
        mix = np.frombuffer(raw, "<f4").reshape(-1, 2).T.copy()
        length = mix.shape[1]
        job["song"]["duration"] = length / SAMPLE_RATE
        # Interleaved: music left, music right, vocals left, vocals right.
        pcm = np.zeros((length, 4), "<i2")
        job.update(state="separate", progress=0, pcm=pcm)

        def emit(start, vocals):
            end = start + vocals.shape[1]
            both = np.concatenate([mix[:, start:end] - vocals, vocals])
            pcm[start:end] = (np.clip(both, -1, 1) * 32767).T
            job.update(ready=end, progress=round(end / length, 3))

        separate(video_id, mix, emit)
        urgent.discard(video_id)

        job["state"] = "save"
        target = song_dir(video_id)
        target.mkdir(exist_ok=True)
        encode(pcm[:, :2], target / "instrumental.m4a")
        encode(pcm[:, 2:], target / "vocals.m4a")
        lyrics.exception()  # wait for it
        with meta_lock:
            write_meta(job["song"])  # written last: its presence marks the song as complete
        job.update(state="done", progress=1)
        # The page may still be reading the live audio; after that the files take over.
        release = threading.Timer(120, job.update, kwargs={"pcm": None})
        release.daemon = True
        release.start()
    except Exception as e:  # shown to the user in the page
        print(f"[{video_id}] {e}", file=sys.stderr)
        job.update(state="error", error=explain(e), pcm=None)
    finally:
        urgent.discard(video_id)


# ---------- queue: songs are prepared in the background, in queue order ----------

QUEUE_FILE = HOME / "queue.json"
queue: list = json.loads(QUEUE_FILE.read_text("utf-8")) if QUEUE_FILE.exists() else []
queue_changed = threading.Event()
queue_changed.set()


def prepare_queue():
    while True:
        queue_changed.wait()
        queue_changed.clear()
        while True:
            todo = next((s["id"] for s in list(queue)
                         if not read_meta(s["id"]) and s["id"] not in jobs), None)
            if not todo:
                break
            job = claim(todo)
            if job:
                process(todo, job)
            else:
                time.sleep(0.5)  # the folder is being moved


# ---------- API ----------

@app.get("/api/search")
def search(q: str):
    q = q.strip()
    if not q:
        return []
    link = re.search(r"(?:v=|youtu\.be/|shorts/|embed/)([A-Za-z0-9_-]{11})", q)
    target = f"https://www.youtube.com/watch?v={link[1]}" if link else f"ytsearch15:{q}"
    try:
        with ydl(extract_flat=True, skip_download=True) as y:
            info = y.extract_info(target, download=False)
    except yt_dlp.utils.DownloadError as e:
        raise HTTPException(502, f"ค้นหาไม่สำเร็จ: {explain(e)}")
    rows = info.get("entries") if "entries" in info else [info]
    return [{"id": r["id"], "title": r.get("title") or "", "channel": r.get("channel") or r.get("uploader") or "",
             "duration": r.get("duration") or 0, "ready": read_meta(r["id"]) is not None}
            for r in rows if r and re.fullmatch(r"[A-Za-z0-9_-]{11}", r.get("id") or "")]


@app.get("/api/songs")
def library():
    paths = sorted(library_store.folder.glob("*/meta.json"), key=lambda p: p.parent.stat().st_ctime, reverse=True)
    metas = [json.loads(p.read_text("utf-8")) for p in paths]
    return [{k: m[k] for k in ("id", "title", "channel", "duration")} | {"hasLyrics": bool(m["lyrics"])}
            for m in metas]


@app.post("/api/songs/{video_id}/prefetch")
def prefetch(video_id: str):
    if not read_meta(video_id):
        request_info(video_id)
    return {"ok": True}


@app.post("/api/songs/{video_id}")
def prepare(video_id: str):
    """Someone is waiting to sing this one: it goes ahead of the queue."""
    if not read_meta(video_id):
        refuse_while_moving()
        urgent.add(video_id)
        job = claim(video_id)
        if job:
            urgent_pool.submit(process, video_id, job)
    return status(video_id)


@app.get("/api/songs/{video_id}")
def status(video_id: str):
    meta = read_meta(video_id)
    job = jobs.get(video_id)
    if not meta and not job:
        raise HTTPException(404, "ไม่พบเพลงนี้")
    out = {"state": "done", "progress": 1, "song": meta, "lyricsDone": True, "ready": 0, "total": 0}
    if job:
        if not meta:
            out |= {k: job[k] for k in ("state", "progress", "song", "lyricsDone")} | {"error": job.get("error")}
        if job["pcm"] is not None:
            out |= {"ready": job["ready"], "total": len(job["pcm"])}
    return out


@app.get("/api/songs/{video_id}/live")
def live_audio(video_id: str, start: int):
    """Raw 16-bit audio that is already separated, from sample `start`, at most 30 seconds."""
    job = jobs.get(video_id)
    pcm = job and job["pcm"]
    if pcm is None or start < 0:
        raise HTTPException(404, "ไม่มีเสียงสด")
    end = min(job["ready"], start + 30 * SAMPLE_RATE)
    return Response(pcm[start:end].tobytes(), media_type="application/octet-stream")


@app.delete("/api/songs/{video_id}")
def remove(video_id: str):
    refuse_while_moving()
    if not read_meta(video_id):
        raise HTTPException(404, "ไม่พบเพลงนี้")
    # The metadata goes first: a file still being streamed cannot be deleted on Windows.
    (song_dir(video_id) / "meta.json").unlink()
    shutil.rmtree(song_dir(video_id), ignore_errors=True)
    jobs.pop(video_id, None)
    return {"ok": True}


@app.post("/api/songs/{video_id}/video")
def prepare_video(video_id: str):
    if not read_meta(video_id) and video_id not in jobs:
        raise HTTPException(404, "ไม่พบเพลงนี้")
    return request_video(video_id)


@app.get("/api/songs/{video_id}/video")
def video_status(video_id: str):
    if (song_dir(video_id) / "video.mp4").exists():
        return {"state": "done", "progress": 1}
    return video_jobs.get(video_id) or {"state": "error", "error": "ยังไม่ได้โหลดวิดีโอ"}


@app.get("/media/{video_id}/video.mp4")
def video_file(video_id: str):
    path = song_dir(video_id) / "video.mp4"
    if not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="video/mp4")


class QueueItem(BaseModel):
    id: str
    title: str
    channel: str = ""
    duration: float = 0


@app.get("/api/queue")
def get_queue():
    out = []
    for item in list(queue):
        if read_meta(item["id"]):
            state = {"state": "done", "progress": 1}
        else:
            job = jobs.get(item["id"])
            state = {k: job.get(k) for k in ("state", "progress", "error")} if job else {"state": "queued", "progress": 0}
        out.append(item | state)
    return out


@app.put("/api/queue")
def set_queue(items: list[QueueItem]):
    unique = {i.id: i.model_dump() for i in items[:200]}
    for video_id in unique:
        song_dir(video_id)  # rejects malformed ids
    with jobs_lock:
        queue[:] = unique.values()
        QUEUE_FILE.write_text(json.dumps(queue, ensure_ascii=False, indent=1), "utf-8")
    queue_changed.set()
    return get_queue()


class LyricsUpdate(BaseModel):
    lyrics: str | None = None
    offset: float | None = None


@app.put("/api/songs/{video_id}/lyrics")
def save_lyrics(video_id: str, body: LyricsUpdate):
    refuse_while_moving()
    change = body.model_dump(exclude_none=True)
    with meta_lock:
        meta = read_meta(video_id)
        if meta:
            meta.update(change)
            write_meta(meta)
            return meta
        job = jobs.get(video_id)
        if not job or not job["song"]:
            raise HTTPException(404, "ไม่พบเพลงนี้")
        job["song"].update(change)  # saved together with the song when it finishes
        job["edited"] = job["edited"] or "lyrics" in change
        return dict(job["song"])


@app.get("/api/lyrics")
def lyrics_search(q: str):
    try:
        return lrclib_search(clean_title(q) or q)[:20]
    except (OSError, ValueError):
        raise HTTPException(502, "ติดต่อเว็บเนื้อเพลงไม่ได้ ลองใหม่อีกครั้ง")


@app.get("/media/{video_id}/{stem}.m4a")
def media(video_id: str, stem: str):
    path = song_dir(video_id) / f"{stem}.m4a"
    if stem not in ("instrumental", "vocals") or not path.exists():
        raise HTTPException(404)
    return FileResponse(path, media_type="audio/mp4")


@app.get("/api/settings")
def settings():
    return {"songsDir": str(library_store.folder), "warning": library_store.warning, "move": library_store.move,
            "version": updater.VERSION, "downloader": yt_dlp.version.__version__}


class Folder(BaseModel):
    path: str


@app.post("/api/settings/folder")
def move_songs(body: Folder):
    """Move every song to another folder and keep new songs there."""
    refuse_while_moving()
    try:
        target = library_store.resolve_target(body.path)
    except FolderError as e:
        raise HTTPException(400, str(e))
    with jobs_lock:
        refuse_while_moving()
        if any(j["state"] not in ("done", "error") for j in jobs.values()) \
                or any(j["state"] == "download" for j in video_jobs.values()):
            raise HTTPException(409, "มีเพลงกำลังเตรียมอยู่ รอให้เสร็จก่อนแล้วลองใหม่")
        library_store.moving = True
    library_store.start_move(target)
    return settings()


@app.post("/api/settings/open-folder")
def open_folder():
    os.startfile(library_store.folder)
    return {"ok": True}


@app.post("/api/settings/downloader")
def refresh_downloader():
    try:
        return {"message": updater.update_downloader()}
    except (OSError, RuntimeError, subprocess.SubprocessError) as e:
        raise HTTPException(502, f"อัปเดตตัวโหลดไม่สำเร็จ: {e}")


@app.get("/api/update")
def update_state():
    return updater.state


@app.post("/api/update/check")
def update_check():
    return updater.check()


@app.post("/api/update/install")
def update_install():
    threading.Thread(target=updater.install, daemon=True).start()
    return updater.state


app.mount("/", StaticFiles(directory=ROOT / "web", html=True))

def start_background():
    for job in (warm_up, prepare_queue, updater.check):
        threading.Thread(target=job, daemon=True).start()


if __name__ == "__main__":
    if "--open" in sys.argv:
        with socket.socket() as probe:
            if probe.connect_ex(("127.0.0.1", PORT)) == 0:  # already running: just show it
                webbrowser.open(f"http://localhost:{PORT}")
                sys.exit("Karaoke is already running, opened it in the browser.")
        threading.Timer(1.5, webbrowser.open, [f"http://localhost:{PORT}"]).start()
    start_background()
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
