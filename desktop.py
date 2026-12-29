"""Desktop window around the karaoke server. Started by the desktop shortcut."""
import ctypes
import os
import socket
import sys
import threading
import time
from pathlib import Path

HOME = Path.home() / ".karaoke"
HOME.mkdir(exist_ok=True)
if sys.stdout is None or sys.stderr is None:  # pythonw has no console: keep a log instead
    log = HOME / "app.log"
    if log.exists() and log.stat().st_size > 1_000_000:
        log.unlink()
    sys.stdout = sys.stderr = open(log, "a", encoding="utf-8", buffering=1)

TITLE = "ออแกน คาราโอเกะ"
ICON = Path(__file__).resolve().parent / "karaoke.ico"
user32 = ctypes.windll.user32
kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)


def show_running_window():
    hwnd = user32.FindWindowW(None, TITLE)
    if hwnd:
        user32.ShowWindow(hwnd, 9)  # restore
        user32.SetForegroundWindow(hwnd)


def free_port(preferred: int) -> int:
    for port in (preferred, 0):
        with socket.socket() as s:
            try:
                s.bind(("127.0.0.1", port))
                return s.getsockname()[1]
            except OSError:
                continue
    raise OSError("no free port")


def main():
    # The installer looks for this name to know whether the app is open.
    mutex = kernel32.CreateMutexW(None, False, "Local\\KaraokeApp")
    if ctypes.get_last_error() == 183:  # already exists
        show_running_window()
        return mutex
    ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID("Karaoke.Desktop")

    import uvicorn
    import webview

    import server
    import updater

    port = free_port(server.PORT)
    web = uvicorn.Server(uvicorn.Config(server.app, host="127.0.0.1", port=port, log_level="warning"))
    threading.Thread(target=web.run, daemon=True).start()
    server.start_background()
    while not web.started:
        time.sleep(0.02)

    class Api:
        def pick_folder(self):
            chosen = window.create_file_dialog(webview.FileDialog.FOLDER)
            return chosen[0] if chosen else None

        def set_fullscreen(self, on):
            if bool(on) != self._full:
                self._full = bool(on)
                window.toggle_fullscreen()

        _full = False

    window = webview.create_window(TITLE, f"http://localhost:{port}/", js_api=Api(), width=1360, height=860,
                                   min_size=(420, 560), background_color="#0f0820")
    updater.on_quit = window.destroy

    def set_icon():
        from System import Action
        from System.Drawing import Icon
        form = window.native
        form.Invoke(Action(lambda: setattr(form, "Icon", Icon(str(ICON)))))

    window.events.shown += set_icon
    webview.start(private_mode=False, storage_path=str(HOME / "webview"))
    os._exit(0)  # unfinished downloads are temporary files; the queue starts them again next time


if __name__ == "__main__":
    main()
