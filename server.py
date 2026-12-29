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

import lyrics
import updater
from library import HOME, FolderError, Library, read_config, write_config

ROOT = Path(__file__).resolve().parent
library_store = Library()
FFMPEG = imageio_ffmpeg.get_ffmpeg_exe()
PORT = int(os.environ.get("KARAOKE_PORT", 8765))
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


class Blocked(Exception):
    """YouTube refuses requests for now. Background work must wait, not insist."""


# Kept in the settings, so that restarting the program does not start asking again.
blocked = {"until": read_config().get("youtubeBlockedUntil", 0), "wait": 1800}


def is_blocked() -> bool:
    return time.time() < blocked["until"]


def note_refusal(error: Exception) -> bool:
    if "not a bot" not in str(error) and "429" not in str(error):
        return False
    if not is_blocked():
        blocked["until"] = time.time() + blocked["wait"]
        blocked["wait"] = min(blocked["wait"] * 2, 6 * 3600)
        write_config(youtubeBlockedUntil=blocked["until"])
    return True


def extract(video_id: str) -> dict:
    try:
        with ydl() as y:
            info = y.extract_info(f"https://www.youtube.com/watch?v={video_id}", download=False, process=False)
    except yt_dlp.utils.DownloadError as e:
        note_refusal(e)
        raise
    if blocked["until"]:  # it answers again
        blocked.update(until=0, wait=1800)
        write_config(youtubeBlockedUntil=0)
        ai_wake.set()
        queue_changed.set()
    return info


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
        rows = lyrics.lrclib_rows(song["title"], song["channel"])
        text = lyrics.pick_timed(rows, song["title"], song["channel"], song["duration"])
        with meta_lock:
            if not job["edited"]:
                song["lyrics"] = text
        if not text:  # use the time until the song is separated
            early_words[song["id"]] = words_pool.submit(find_words, dict(song))
            words_pool.submit(lyrics.get_ready)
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
            words = lyrics_pool.submit(add_lyrics, job)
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
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(encode, (pcm[:, :2], pcm[:, 2:]), (target / "instrumental.m4a", target / "vocals.m4a")))
        words.exception()  # wait for it
        with meta_lock:
            write_meta(job["song"])  # written last: its presence marks the song as complete
        job.update(state="done", progress=1)
        if not job["song"]["lyrics"].strip():
            request_ai(video_id)
        # The page may still be reading the live audio; after that the files take over.
        release = threading.Timer(120, job.update, kwargs={"pcm": None})
        release.daemon = True
        release.start()
    except Exception as e:  # shown to the user in the page
        print(f"[{video_id}] {e}", file=sys.stderr)
        job.update(state="error", error=explain(e), pcm=None, refused=note_refusal(e))
    finally:
        urgent.discard(video_id)


# ---------- AI lyrics: one song at a time, the last one asked for goes first ----------

RETRY_EVERY = 1800  # seconds
ai_jobs: dict = {}
early_words: dict = {}  # searches started while the song was still downloading
words_pool = ThreadPoolExecutor(3)
ai_waiting: list = []
ai_lock = threading.Lock()
ai_wake = threading.Event()


def request_ai(video_id: str, first=True) -> dict:
    with ai_lock:
        job = ai_jobs.get(video_id)
        if not job or job["state"] in ("done", "none", "error"):
            job = ai_jobs[video_id] = {"state": "wait", "progress": 0}
            ai_waiting.insert(0 if first else len(ai_waiting), video_id)
        elif first and video_id in ai_waiting:
            ai_waiting.remove(video_id)
            ai_waiting.insert(0, video_id)
    ai_wake.set()
    return job


def find_words(meta: dict) -> list:
    """Texts that might be this song's words, without asking YouTube: (source, lines, only lyrics?)."""
    if meta["lyrics"].strip() and not waiting_for_words(meta):
        return [("text", lyrics.plain_lines(meta["lyrics"]), True)]
    found, seen = [], set()
    for row in lyrics.lrclib_rows(meta["title"], meta["channel"]):
        lines = lyrics.plain_lines(row["text"])
        key = lyrics.squash("".join(lines))[:200]
        if key and key not in seen and len(seen) < 4:
            seen.add(key)
            found.append(("lrclib", lines, True))
    return found


def waiting_for_words(meta: dict) -> bool:
    """The lyrics are only what the AI heard, because YouTube could not be searched at the time."""
    return meta.get("lyricsSource") == "heard" and meta.get("retryWords", True)


def videos_about(query: str) -> list:
    if is_blocked():
        raise Blocked
    try:
        with ydl(extract_flat=True, skip_download=True) as y:
            return song_rows(y.extract_info(f"ytsearch8:{query} เนื้อเพลง", download=False)["entries"])
    except yt_dlp.utils.DownloadError as e:  # refused, or no internet: worth another try later
        note_refusal(e)
        raise Blocked from e


PAUSE = 5  # seconds between videos that are only opened to read their description


def youtube_words(meta: dict, words: list):
    """Words from video descriptions, one at a time: the caller stops as soon as one fits."""
    opened = set()

    def described(video_id):
        if video_id in opened:
            return
        with infos_lock:
            known = video_id in infos
        if not known:
            if is_blocked():
                raise Blocked
            if opened:
                time.sleep(PAUSE)
        opened.add(video_id)
        try:
            lines = lyrics.description_words(request_info(video_id).result().get("description") or "")
        except yt_dlp.utils.DownloadError as e:
            if note_refusal(e):
                raise Blocked from e
            return  # this one video is unavailable
        if lines:
            yield "youtube", lines, False

    yield from described(meta["id"])
    same = [r for r in videos_about(lyrics.clean_title(meta["title"])) if lyrics.is_same_song(meta["title"], r["title"])]
    for row in [r for r in same if r["id"] != meta["id"]][:3]:
        yield from described(row["id"])
    # The title led nowhere (another alphabet, say): search for a line that was heard.
    rows = videos_about(lyrics.memorable(words))[:3]
    for row in rows:
        for r in lyrics.lrclib_rows(row["title"], row["channel"])[:2]:
            yield "lrclib", lyrics.plain_lines(r["text"]), True
    for row in rows[:2]:
        yield from described(row["id"])


def make_lyrics(video_id: str, job: dict):
    meta = read_meta(video_id)
    if not meta:
        job["state"] = "none"
        return
    job["state"] = "search"
    given = bool(meta["lyrics"].strip()) and not waiting_for_words(meta)
    early = early_words.pop(video_id, None)
    candidates = early.result() if early and not given else find_words(meta)
    if lyrics.model_missing():
        if shutil.disk_usage(HOME).free < 5_000_000_000:
            raise RuntimeError("พื้นที่ในไดรฟ์ไม่พอสำหรับ AI ฟังเสียงร้อง ต้องว่างอย่างน้อย 5 GB")
        job.update(state="model", progress=0)
        lyrics.fetch_model(lambda p: job.update(progress=round(p, 3)))
    while urgent:  # someone is waiting for a song: that comes first
        time.sleep(0.2)
    job.update(state="listen", progress=0)
    raw = ffmpeg(["-i", str(song_dir(video_id) / "vocals.m4a"), "-f", "f32le", "-ac", "1", "-ar", str(lyrics.RATE), "-"])
    audio = np.frombuffer(raw, "<f4").copy()
    known = meta["title"] + "".join("".join(lines) for _, lines, _ in candidates)
    thai = len(re.findall("[ก-๙]", known)) > len(re.findall("[A-Za-z]", known)) * 0.3
    words = lyrics.listen(audio, "th" if thai else None, lambda p: job.update(progress=round(p, 3)))
    text, source = lyrics.time_words(candidates, words, audio)
    retry = False
    if source == "heard" and given:
        text = ""  # the words given by the user do not fit: keep them rather than replace them
    elif source == "heard":
        job.update(state="search", progress=0)
        try:
            for candidate in youtube_words(meta, words):
                better = lyrics.time_words([candidate], words, audio)
                if better[1] != "heard":
                    text, source = better
                    break
        except Blocked:
            retry = True
    while library_store.moving:
        time.sleep(0.5)
    with meta_lock:
        now = read_meta(video_id)
        if now and now["lyrics"] == meta["lyrics"]:  # not edited by the user in the meantime
            now["aiTried"] = True
            if text and not (source == "heard" and meta["lyrics"].strip()):
                now.update(lyrics=text, offset=0, lyricsSource=source)
            if source == "heard" and not given:
                now["retryWords"] = retry
            else:
                now.pop("retryWords", None)
            write_meta(now)
    job.update(state="done" if text else "none", progress=1)


def request_unfinished():
    """Songs stored without lyrics, and songs whose words could not be searched because of a refusal."""
    for path in library_store.folder.glob("*/meta.json"):
        try:
            meta = json.loads(path.read_text("utf-8"))
            empty = not meta["lyrics"].strip() and not meta.get("aiTried") and not meta.get("lyricsSource")
            if empty or (waiting_for_words(meta) and not is_blocked()):
                request_ai(meta["id"], first=False)
        except (OSError, ValueError, KeyError):
            continue

def ai_worker():
    request_unfinished()
    looked = time.time()
    while True:
        if not ai_wake.wait(30):
            lyrics.unload()
            ai_wake.wait(600)
        ai_wake.clear()
        if not ai_waiting and not is_blocked() and time.time() - looked > RETRY_EVERY:
            looked = time.time()
            request_unfinished()
        while ai_waiting:
            with ai_lock:
                video_id = ai_waiting.pop(0)
            job = ai_jobs[video_id]
            try:
                make_lyrics(video_id, job)
            except Exception as e:
                print(f"[{video_id}] AI lyrics: {type(e).__name__}: {e}", file=sys.stderr)
                job.update(state="error", error=explain(e))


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
                         if not read_meta(s["id"]) and jobs.get(s["id"], {"refused": True}).get("refused")), None)
            if not todo:
                break
            if is_blocked():  # the songs keep their place and are tried again later
                queue_changed.wait(60)
                queue_changed.clear()
                continue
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
    return song_rows(info.get("entries") if "entries" in info else [info])


def song_rows(rows) -> list:
    return [{"id": r["id"], "title": r.get("title") or "", "channel": r.get("channel") or r.get("uploader") or "",
             "duration": r.get("duration") or 0, "ready": read_meta(r["id"]) is not None}
            for r in rows if r and re.fullmatch(r"[A-Za-z0-9_-]{11}", r.get("id") or "")]


@app.get("/api/songs")
def library():
    paths = sorted(library_store.folder.glob("*/meta.json"), key=lambda p: p.parent.stat().st_ctime, reverse=True)
    metas = [json.loads(p.read_text("utf-8")) for p in paths]
    busy = {k for k, j in ai_jobs.items() if j["state"] not in ("done", "none", "error")}
    return [{k: m[k] for k in ("id", "title", "channel", "duration")} | {"hasLyrics": bool(m["lyrics"].strip()), "aiBusy": m["id"] in busy}
            for m in metas]


prefetched: list = []


@app.post("/api/songs/{video_id}/prefetch")
def prefetch(video_id: str):
    """Only a guess that the song will be sung, so it gives way when there are many or YouTube refuses."""
    now = time.time()
    if not read_meta(video_id) and not is_blocked():
        prefetched[:] = [t for t in prefetched if now - t < 600]
        if len(prefetched) < 12 and (not prefetched or now - prefetched[-1] > 4):
            prefetched.append(now)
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
    out = {"state": "done", "progress": 1, "song": meta, "lyricsDone": True, "ready": 0, "total": 0, "ai": ai_jobs.get(video_id)}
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


# ---------- favourites, playlists and history ----------

COLLECTIONS_FILE = HOME / "collections.json"


class Playlist(BaseModel):
    name: str
    songs: list[QueueItem] = []


class Collections(BaseModel):
    favorites: list[QueueItem] = []
    history: list[QueueItem] = []
    playlists: list[Playlist] = []


@app.get("/api/collections")
def get_collections():
    try:
        return Collections.model_validate_json(COLLECTIONS_FILE.read_text("utf-8"))
    except FileNotFoundError:
        return Collections()
    except (OSError, ValueError):
        raise HTTPException(500, "อ่านเพลงโปรดและเพลย์ลิสต์ไม่ได้")  # never overwrite it with an empty one


@app.put("/api/collections")
def set_collections(body: Collections):
    body.history = body.history[:200]
    for item in [*body.favorites, *body.history, *(s for p in body.playlists for s in p.songs)]:
        song_dir(item.id)  # rejects malformed ids
    with jobs_lock:
        tmp = COLLECTIONS_FILE.with_suffix(".tmp")
        tmp.write_text(body.model_dump_json(indent=1), "utf-8")
        tmp.replace(COLLECTIONS_FILE)
    return body


# ---------- charts ----------

CHARTS_FILE = HOME / "charts.json"
CHART_HOURS = 6
CHARTS = {
    # YouTube's own weekly chart, "Top 100 Music Videos Thailand".
    "hits": "https://www.youtube.com/playlist?list=PL4fGSI1pDJn5J-6eohuDgVr8lTdRpcVQo",
    # Music videos uploaded within the last month.
    "new": "https://www.youtube.com/results?sp=EgQIBBAB&search_query=" + urllib.parse.quote("เพลงใหม่ official mv"),
}
chart_locks = {name: threading.Lock() for name in CHARTS}


def read_charts() -> dict:
    try:
        return json.loads(CHARTS_FILE.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


@app.get("/api/charts/{name}")
def chart(name: str):
    if name not in CHARTS:
        raise HTTPException(404)
    with chart_locks[name]:
        saved = read_charts().get(name)
        if not saved or time.time() - saved["at"] > CHART_HOURS * 3600:
            try:
                with ydl(extract_flat=True, skip_download=True, playlistend=50) as y:
                    rows = song_rows(y.extract_info(CHARTS[name], download=False).get("entries") or [])
                rows = [r for r in rows if 90 <= r["duration"] <= 480]
                if rows:
                    with jobs_lock:
                        saved = {"at": time.time(), "songs": rows}
                        CHARTS_FILE.write_text(json.dumps(read_charts() | {name: saved}, ensure_ascii=False), "utf-8")
            except yt_dlp.utils.DownloadError as e:
                if not saved:
                    raise HTTPException(502, f"โหลดรายการเพลงไม่สำเร็จ: {explain(e)}")
    return [r | {"ready": read_meta(r["id"]) is not None} for r in (saved or {"songs": []})["songs"]]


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
            if "lyrics" in change:
                meta["lyricsSource"] = "user"
                meta.pop("retryWords", None)
            write_meta(meta)
            return meta
        job = jobs.get(video_id)
        if not job or not job["song"]:
            raise HTTPException(404, "ไม่พบเพลงนี้")
        job["song"].update(change)  # saved together with the song when it finishes
        job["edited"] = job["edited"] or "lyrics" in change
        return dict(job["song"])


@app.get("/api/ai")
def ai_state():
    busy = [j for j in list(ai_jobs.values()) if j["state"] not in ("done", "none", "error")]
    now = next((j for j in busy if j["state"] != "wait"), busy[0] if busy else {"state": "done", "progress": 1})
    return {"left": len(busy), "state": now["state"], "progress": now["progress"]}


@app.post("/api/songs/{video_id}/ai-lyrics")
def ai_lyrics(video_id: str):
    """Find and time the lyrics, or time the words that are already there."""
    refuse_while_moving()
    if not read_meta(video_id):
        raise HTTPException(409, "รอเตรียมเพลงให้เสร็จก่อน")
    return request_ai(video_id)


@app.get("/api/lyrics")
def lyrics_search(q: str):
    try:
        return lyrics.lrclib_search(lyrics.clean_title(q) or q)[:20]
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
    for job in (warm_up, prepare_queue, ai_worker, updater.check):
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
