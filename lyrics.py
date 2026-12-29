"""Lyrics: find the words on the web, and let an AI listen to the vocals to time them.

1. lrclib.net already has timed lyrics for many songs.
2. Otherwise untimed words are collected (lrclib, YouTube descriptions) and Whisper listens to the
   separated vocals. Words that match what was heard get the time at which they were heard.
3. If no words are found anywhere, what Whisper heard becomes the lyrics.
"""
import bisect
import ctypes
import gc
import json
import re
import sys
import threading
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np

MODEL = "Systran/faster-whisper-large-v3"
MODEL_REVISION = "edaa852ec7e145841d8ffdb056a99866b5f0a478"
MODEL_DIR = Path.home() / ".karaoke" / "models" / "whisper-large-v3"
MODEL_BYTES = 3_090_000_000
MODEL_FILES = ("config.json", "model.bin", "preprocessor_config.json", "tokenizer.json", "vocabulary.json")
RATE = 16000  # what Whisper listens to

# ---------- text ----------

NOISE = re.compile(
    r"official|music\s*video|lyrics?|video|audio|karaoke|cover(\s*version)?|live\s*session|\bm/?v\b|\bhd\b|\b4k\b"
    r"|เนื้อเพลง|คาราโอเกะ", re.I)
STAMP = re.compile(r"\[[^\]]*\]|<\d+:[\d.]+>")


def clean_title(title: str) -> str:
    title = re.sub(r"[\(\[【「].*?[\)\]】」]", " ", title)
    title = NOISE.sub(" ", title)
    return re.sub(r"\s+", " ", title).strip(" -|:")


def squash(text: str) -> str:
    # Keep combining marks: Thai vowels and tone marks are not matched by \w.
    return re.sub(r"[\s\-_|:,.!?'\"’“”()\[\]&/…*~]+", "", text).lower()


def title_parts(title: str) -> list:
    return [p.strip() for p in re.split(r"\s[-–|]\s|[|:]", clean_title(title)) if p.strip()]


def plain_lines(text: str) -> list:
    return [line for line in (STAMP.sub("", raw).strip() for raw in text.splitlines()) if line]


def stamp(seconds: float) -> str:
    cents = round(max(seconds, 0) * 100)
    return f"[{cents // 6000:02d}:{cents // 100 % 60:02d}.{cents % 100:02d}]"


def to_lrc(lines: list) -> str:
    """lines: (start, end, text) in order. A blank stamped line marks a pause."""
    out = []
    for i, (start, end, text) in enumerate(lines):
        out.append(f"{stamp(start)} {text}")
        if i + 1 == len(lines) or lines[i + 1][0] - end > 1.5:
            out.append(stamp(end + 0.2))
    return "\n".join(out)


# ---------- finding words ----------

def lrclib_search(query: str) -> list:
    url = "https://lrclib.net/api/search?" + urllib.parse.urlencode({"q": query})
    req = urllib.request.Request(url, headers={"User-Agent": "local-karaoke/1.1"})
    with urllib.request.urlopen(req, timeout=20) as res:
        rows = json.load(res)
    return [{
        "title": r.get("trackName") or "",
        "artist": r.get("artistName") or "",
        "duration": r.get("duration") or 0,
        "synced": bool(r.get("syncedLyrics")),
        "text": r.get("syncedLyrics") or r.get("plainLyrics") or "",
    } for r in rows if r.get("syncedLyrics") or r.get("plainLyrics")]


def lrclib_rows(title: str, channel: str) -> list:
    """Every lrclib result whose song name appears in the video title."""
    parts = title_parts(title)
    queries = [clean_title(title), *(f"{p} {channel}" for p in parts), *parts]
    haystack, rows = squash(title + channel), []
    for query in list(dict.fromkeys(queries))[:6]:
        try:
            found = [r for r in lrclib_search(query) if squash(r["title"]) and squash(r["title"]) in haystack]
        except (OSError, ValueError):
            continue
        rows += found
        if any(r["synced"] and squash(r["artist"]) in haystack for r in found):
            break
    return rows


def pick_timed(rows: list, title: str, channel: str, duration: float) -> str:
    """Timed lyrics are used as they are only when name, artist and length all match the video."""
    haystack = squash(title + channel)
    good = [r for r in rows if r["synced"] and squash(r["artist"]) in haystack and abs(r["duration"] - duration) <= 10]
    return min(good, key=lambda r: abs(r["duration"] - duration))["text"] if good else ""


CREDIT = re.compile(r"https?://|www\.|@|#|ซ้ำ|^[.\-_=*\s]+$|\d{3}-?\d{3}|^\S[^:]{0,40}\s?:\s")
LABEL = re.compile(r"^\s*(?:[A-Z]{1,3}\.?\d+[.):]?\s|[A-Z]{1,3}[.):]\s|\*+|\((?:intro|verse|hook|chorus|bridge)[^)]*\))\s*", re.I)


def description_words(text: str) -> list:
    """The lines of a video description that could be lyrics. Wrong ones are weeded out by listening."""
    out = []
    for line in text.splitlines():
        if CREDIT.search(line):
            continue
        line = LABEL.sub("", line).strip()
        if 4 <= len(squash(line)) <= 90:
            out.append(line)
    return out if len(out) >= 8 else []


def is_same_song(title: str, other: str) -> bool:
    other = squash(other)
    return any(len(squash(p)) >= 3 and squash(p) in other for p in title_parts(title))


# ---------- listening ----------

_whisper = None
_lock = threading.Lock()


def model_missing() -> bool:
    return not all((MODEL_DIR / name).exists() for name in MODEL_FILES)


def fetch_model(report):
    """Downloaded once, the first time a song needs it. An interrupted download continues."""
    if not model_missing():
        return
    from huggingface_hub import snapshot_download
    done = threading.Event()

    def watch():
        while not done.wait(1):
            size = sum(f.stat().st_size for f in MODEL_DIR.rglob("*") if f.is_file())
            report(min(size / MODEL_BYTES, 0.99))

    threading.Thread(target=watch, daemon=True).start()
    try:
        snapshot_download(MODEL, revision=MODEL_REVISION, local_dir=str(MODEL_DIR), allow_patterns=list(MODEL_FILES))
    finally:
        done.set()


def load_whisper(device=None):
    global _whisper
    if _whisper is None:
        import torch  # also puts the CUDA libraries where CTranslate2 finds them
        from faster_whisper import WhisperModel
        device = device or ("cuda" if torch.cuda.is_available() else "cpu")
        _whisper = WhisperModel(str(MODEL_DIR), device=device,
                                compute_type="int8_float16" if device == "cuda" else "int8"), device
    return _whisper


def get_ready():
    if not model_missing():
        with _lock:
            load_whisper()


def unload():
    """Frees about 2 GB of graphics memory when nothing is waiting."""
    global _whisper
    with _lock:
        _whisper = None
        gc.collect()


def loudness(audio: np.ndarray) -> np.ndarray:
    """RMS of every 20 ms."""
    step = RATE // 50
    frames = audio[:len(audio) // step * step].reshape(-1, step)
    return np.sqrt((frames ** 2).mean(1) + 1e-12)


def voiced_frames(audio: np.ndarray) -> np.ndarray:
    level = np.convolve(loudness(audio), np.ones(5) / 5, "same")
    return level > max(0.006, 0.12 * float(np.percentile(level, 95)))


def clips(audio: np.ndarray, longest=14.0) -> list:
    """Stretches with singing, cut at the quietest moments. Short ones, because Thai text is long in
    Whisper's tokens and a full 30-second window loses its end."""
    voiced, level = voiced_frames(audio), loudness(audio)
    spans, start, last = [], None, 0
    for i, on in enumerate(voiced):
        if on:
            if start is None:
                start = i
            last = i
        elif start is not None and i - last > 40:  # 0.8 s of silence
            spans.append((start, last + 1))
            start = None
    if start is not None:
        spans.append((start, last + 1))
    out, limit = [], int(longest * 50)
    for a, b in spans:
        while b - a > limit:
            low = a + limit // 2
            cut = low + int(np.argmin(np.convolve(level[low:a + limit], np.ones(9) / 9, "same")))
            out.append((a, cut))
            a = cut
        if b - a >= 15:
            out.append((a, b))
    joined = []  # neighbours that fit together give Whisper more context
    for a, b in out:
        if joined and b - joined[-1][0] <= limit and a - joined[-1][1] < 100:
            joined[-1] = (joined[-1][0], b)
        else:
            joined.append((a, b))
    end = len(audio) / RATE
    return [{"start": max(a / 50 - 0.15, 0), "end": min(b / 50 + 0.15, end)} for a, b in joined]


def listen(audio: np.ndarray, language: str | None, report=lambda p: None) -> list:
    """Returns the words heard: (start, end, text, probability)."""
    parts = clips(audio)
    if not parts:
        return []

    def run():
        from faster_whisper import BatchedInferencePipeline
        model, device = load_whisper()
        segments, _ = BatchedInferencePipeline(model).transcribe(
            audio, language=language, clip_timestamps=parts, vad_filter=False, word_timestamps=True,
            batch_size=4 if device == "cuda" else 1, beam_size=5, repetition_penalty=1.05, no_repeat_ngram_size=0)
        words = []
        for s in segments:
            report(min(s.end * RATE / len(audio), 1))
            # Whisper loops on wordless singing; such text squeezes far better than real words.
            if s.avg_logprob < -1.1 or s.compression_ratio > 6:
                continue
            words += [(float(w.start), float(w.end), w.word, float(w.probability)) for w in s.words or []]
            if words:
                words.append((words[-1][1], words[-1][1], " ", 1.0))
        return words

    global _whisper
    with _lock:
        try:
            return run()
        except (RuntimeError, ValueError) as e:  # too little graphics memory, or an old card
            print(f"whisper on the graphics card: {e}", file=sys.stderr)
            _whisper = None
            gc.collect()
            load_whisper("cpu")
            try:
                return run()
            finally:
                _whisper = None


# ---------- placing words in time ----------

def heard_letters(words: list):
    """One entry per letter heard, with the time it was sung."""
    letters, times = [], []
    for start, end, text, _ in words:
        text = squash(text)
        for i, ch in enumerate(text):
            letters.append(ch)
            times.append((start + (end - start) * i / len(text), start + (end - start) * (i + 1) / len(text)))
    return letters, times


def occurrences(line: str, letters: list, least=0.5) -> list:
    """Every place where the line was roughly heard: (first, last + 1, score). Sellers' algorithm."""
    n = len(letters)
    cost, begin = [0] * (n + 1), list(range(n + 1))
    for i, ch in enumerate(line, 1):
        diagonal, diagonal_begin = cost[0], begin[0]
        cost[0] = i
        for j in range(1, n + 1):
            up, up_begin = cost[j], begin[j]
            best, origin = diagonal + (ch != letters[j - 1]), diagonal_begin
            if up + 1 < best:
                best, origin = up + 1, up_begin
            if cost[j - 1] + 1 < best:
                best, origin = cost[j - 1] + 1, begin[j - 1]
            cost[j], begin[j] = best, origin
            diagonal, diagonal_begin = up, up_begin
    found = sorted(((1 - cost[j] / len(line), begin[j], j) for j in range(1, n + 1)
                    if 1 - cost[j] / len(line) >= least and j > begin[j]), reverse=True)
    kept = []
    for score, a, b in found:
        if all(min(b, d) - max(a, c) < 0.4 * len(line) for c, d, _ in kept):
            kept.append((a, b, score))
    return kept


def place(lines: list, words: list):
    """Choose non-overlapping places for the lines; repeated choruses may use a line again.

    Returns (placed, coverage): placed is [(start, end, line number)], coverage the share of what was
    heard that these lines explain, which tells whether they belong to this song at all.
    """
    letters, times = heard_letters(words)
    spots = []
    for number, line in enumerate(lines):
        key = squash(line)
        if len(key) >= 4:
            spots += [(b, a, number, score) for a, b, score in occurrences(key, letters)]
    spots.sort()
    best, back = [], []
    for i, (b, a, number, score) in enumerate(spots):
        size = b - a
        top, origin = 0.0, -1
        for k in range(i):
            if spots[k][0] <= a + 2:
                follow = 0.12 * size if spots[k][2] + 1 == number else -0.02 * size
                if best[k] + follow > top:
                    top, origin = best[k] + follow, k
        best.append(top + (score - 0.35) * size)
        back.append(origin)
    chosen, i = [], int(np.argmax(best)) if best else -1
    while i >= 0:
        chosen.append(spots[i])
        i = back[i]
    chosen.reverse()
    placed = [(times[a][0], times[b - 1][1], number) for b, a, number, _ in chosen]
    coverage = sum((b - a) * score for b, a, _, score in chosen) / max(len(letters), 1)
    return placed, coverage


def fill_gaps(placed: list, lines: list, voiced: np.ndarray, whole: bool) -> list:
    """Lines that were not recognised go where someone is singing between their neighbours."""
    singing = np.flatnonzero(voiced) / 50
    end_of_song = len(voiced) / 50
    out = []
    borders = [(0.0, 0.0, -1), *placed, (end_of_song, end_of_song, len(lines))]
    for left, right in zip(borders, borders[1:]):
        if left[2] >= 0:
            out.append((left[0], left[1], lines[left[2]]))
        missing = list(range(left[2] + 1, right[2]))
        outside = left[2] < 0 or right[2] >= len(lines)
        if not missing or (outside and not whole):
            continue
        room = singing[bisect.bisect_left(singing, left[1] + 0.1):bisect.bisect_left(singing, right[0] - 0.1)]
        sizes = np.array([max(len(squash(lines[n])), 1) for n in missing], float)
        # Nobody sings faster than about 25 letters a second: too little singing means the lines were skipped.
        if len(room) / 50 < sizes.sum() / 25:
            continue
        marks = np.concatenate([[0], np.cumsum(sizes) / sizes.sum()]) * (len(room) - 1)
        for n, a, b in zip(missing, marks, marks[1:]):
            out.append((float(room[int(a)]), float(room[int(b)]), lines[n]))
    return out


def word_ends(text: str) -> list:
    """Where words end. Thai has no spaces between words; Windows' own ICU library knows the dictionary."""
    try:
        icu = ctypes.WinDLL("icu.dll")
        icu.ubrk_open.restype = ctypes.c_void_p
        raw, code = text.encode("utf-16-le"), ctypes.c_int(0)
        it = icu.ubrk_open(1, b"th", raw, len(raw) // 2, ctypes.byref(code))
        if code.value > 0 or not it:
            raise OSError(f"ICU error {code.value}")
        it, ends = ctypes.c_void_p(it), []
        while (at := icu.ubrk_next(it)) != -1:
            ends.append(at)
        icu.ubrk_close(it)
        return ends if len(raw) // 2 == len(text) else [m.end() for m in re.finditer(r"\S+|\s+", text)]
    except (OSError, AttributeError):  # Windows before 10 version 1903
        return [m.end() for m in re.finditer(r"\S+|\s+", text)]


def heard_lines(words: list, longest=36) -> list:
    """Break what was heard into lines at pauses and spaces, never inside a word."""
    text, times = "", []
    for start, end, part, _ in words:
        for i in range(len(part)):
            times.append((start + (end - start) * i / len(part), start + (end - start) * (i + 1) / len(part)))
        text += part
    tokens, at = [], 0
    for end in word_ends(text):
        tokens.append((times[at][0], times[end - 1][1], text[at:end]))
        at = end
    out, now = [], []

    def flush(count):
        line = "".join(w[2] for w in now[:count]).strip(" ,.")
        sung = [w for w in now[:count] if w[2].strip()]
        if len(squash(line)) > 1:
            out.append((sung[0][0], sung[-1][1], line))
        del now[:count]

    def pause_before(i):
        """Silence between the sung words around position i."""
        before = next((w for w in reversed(now[:i]) if w[2].strip()), None)
        after = next((w for w in now[i:] if w[2].strip()), None)
        return after[0] - before[1] if before and after else 0

    for token in tokens:
        now.append(token)
        if not token[2].strip():
            continue
        if len(now) > 1 and pause_before(len(now) - 1) > 0.7:
            flush(len(now) - 1)
        while len(squash("".join(w[2] for w in now))) > longest:
            def merit(i):
                size = len(squash("".join(w[2] for w in now[:i])))
                spaced = not now[i - 1][2].strip()
                return min(pause_before(i), 1) * 3 + spaced - abs(size - longest * 0.65) / longest * 1.5
            if len(now) < 2:
                break
            flush(max(range(1, len(now)), key=merit))
    flush(len(now))
    return out

def snap(timed: list, audio: np.ndarray) -> list:
    """Whisper often starts a word during the silence before it: move to where the voice comes in."""
    level = loudness(audio)
    out = []
    for i, (start, end, text) in enumerate(timed):
        a, b = int(start * 50), int(min(start + 1.5, end) * 50)
        near = level[a:max(int(end * 50), a + 1)]
        loud = np.flatnonzero(level[a:b] > 0.25 * float(np.percentile(near, 80))) if len(near) else []
        if len(loud):
            start = max(start, (a + int(loud[0])) / 50 - 0.05)
        out.append((start, max(end, start + 0.3), text))
    return out


def add_unwritten(timed: list, words: list) -> list:
    """Singing that the written words do not cover (an extra verse, say) is kept as it was heard."""
    extra = []
    for start, end, text in heard_lines([w for w in words if not any(a - 0.3 < (w[0] + w[1]) / 2 < b + 0.3 for a, b, _ in timed)]):
        inside = [w[3] for w in words if start <= w[0] < end and w[2].strip()]
        if len(squash(text)) >= 12 and inside and np.mean(inside) > 0.7:
            extra.append((start, end, text))
    return sorted(timed + extra)


def memorable(words: list) -> str:
    """A stretch heard clearly, to look the song up by its words."""
    lines = heard_lines(words)
    def clarity(line):
        inside = [w[3] for w in words if line[0] <= w[0] < line[1] and w[2].strip()]
        return (float(np.mean(inside)) if inside else 0) * min(len(squash(line[2])), 28)
    return " ".join(line[2] for line in sorted(sorted(lines, key=clarity, reverse=True)[:2]))


def time_words(candidates: list, words: list, audio: np.ndarray):
    """candidates: (source, lines, whole). Returns (lyrics as LRC, source), or ("", "")."""
    voiced, best = voiced_frames(audio), None
    for source, lines, whole in candidates:
        placed, coverage = place(lines, words)
        if placed and (best is None or coverage > best[0] + 0.03):
            best = coverage, source, lines, whole, placed
    if best and best[0] >= 0.4:
        _, source, lines, whole, placed = best
        return to_lrc(snap(add_unwritten(fill_gaps(placed, lines, voiced, whole), words), audio)), source
    heard = heard_lines(words)
    return (to_lrc(snap(heard, audio)), "heard") if len(heard) >= 3 else ("", "")
