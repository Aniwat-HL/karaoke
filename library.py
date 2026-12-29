"""Where songs are stored, and moving them to another folder."""
import json
import os
import re
import shutil
import threading
import winreg
from pathlib import Path

HOME = Path.home() / ".karaoke"
CONFIG = HOME / "config.json"
SONG_ID = re.compile(r"[A-Za-z0-9_-]{11}")


class FolderError(ValueError):
    """The chosen folder cannot be used; the message is shown to the user."""


def default_folder() -> Path:
    try:
        key = r"Software\Microsoft\Windows\CurrentVersion\Explorer\User Shell Folders"
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, key) as k:
            music = Path(os.path.expandvars(winreg.QueryValueEx(k, "My Music")[0]))
    except OSError:
        music = Path.home() / "Music"
    return music / "Karaoke"


def read_config() -> dict:
    try:
        return json.loads(CONFIG.read_text("utf-8"))
    except (OSError, ValueError):
        return {}


def write_config(**change):
    HOME.mkdir(exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(read_config() | change, ensure_ascii=False, indent=1), "utf-8")
    tmp.replace(CONFIG)


def is_song(folder: Path) -> bool:
    return bool(SONG_ID.fullmatch(folder.name)) and (folder / "meta.json").is_file()


class Library:
    def __init__(self):
        self.warning = ""
        chosen = read_config().get("songsDir")
        self.folder = Path(chosen) if chosen else default_folder()
        try:
            self.folder.mkdir(parents=True, exist_ok=True)
        except OSError:  # e.g. an external drive that is not plugged in
            self.warning = f"เปิดโฟลเดอร์ {self.folder} ไม่ได้ จึงใช้โฟลเดอร์ปกติชั่วคราว"
            self.folder = default_folder()
            self.folder.mkdir(parents=True, exist_ok=True)
        self.moving = False
        self.move = {"state": "idle", "progress": 0}

    def resolve_target(self, text: str) -> Path:
        target = Path(text.strip().strip('"'))
        if not target.is_absolute():
            raise FolderError("ใส่ที่อยู่โฟลเดอร์แบบเต็ม เช่น D:\\Karaoke")
        try:
            target = target.resolve()
            current = self.folder.resolve()
            if target.is_dir() and target != current and target.name.lower() != "karaoke" \
                    and any(target.iterdir()) and not any(is_song(p) for p in target.iterdir() if p.is_dir()):
                target = target / "Karaoke"  # do not scatter songs among the user's other files
            if target == current:
                raise FolderError("เพลงอยู่ในโฟลเดอร์นี้อยู่แล้ว")
            if current in target.parents:
                raise FolderError("เลือกโฟลเดอร์ที่อยู่นอกโฟลเดอร์เพลงเดิม")
            target.mkdir(parents=True, exist_ok=True)
            probe = target / ".karaoke-write-test"
            probe.write_bytes(b"")
            probe.unlink()
            need = sum(f.stat().st_size for s in self.folder.iterdir() if s.is_dir() and is_song(s)
                       for f in s.iterdir())
            if shutil.disk_usage(target).free < need + 50_000_000:
                raise FolderError("พื้นที่ในไดรฟ์ปลายทางไม่พอ")
        except OSError as e:
            raise FolderError(f"ใช้โฟลเดอร์นี้ไม่ได้: {e.strerror or e}")
        return target

    def start_move(self, target: Path):
        """The caller has set self.moving, which stops everything else from writing songs."""
        self.move = {"state": "moving", "progress": 0}
        threading.Thread(target=self._move, args=(target,), daemon=True).start()

    def _move(self, target: Path):
        """Copy everything, switch over, and only then delete: a failure never loses a song."""
        source, partial, copied = self.folder, None, []
        try:
            songs = [p for p in source.iterdir() if p.is_dir() and is_song(p)]
            for n, song in enumerate(songs):
                self.move["progress"] = round(n / len(songs), 3)
                goal = target / song.name
                if is_song(goal):
                    continue  # the target already has this song: leave both copies alone
                partial = target / (song.name + ".partial")
                shutil.rmtree(partial, ignore_errors=True)
                shutil.copytree(song, partial)
                if goal.exists():
                    shutil.rmtree(goal)  # leftovers of an unfinished download
                partial.rename(goal)
                partial = None
                copied.append(song)
            write_config(songsDir=str(target))
            self.folder, self.warning = target, ""
            for song in copied:
                shutil.rmtree(song, ignore_errors=True)
            try:
                source.rmdir()  # only succeeds when empty
            except OSError:
                pass
            self.move = {"state": "done", "progress": 1, "count": len(copied)}
        except OSError as e:
            if partial:
                shutil.rmtree(partial, ignore_errors=True)
            self.move = {"state": "error", "error": f"ย้ายไม่สำเร็จ เพลงยังอยู่ที่เดิม: {e.strerror or e}"}
        finally:
            self.moving = False
