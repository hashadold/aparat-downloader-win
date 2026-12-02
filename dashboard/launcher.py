"""Windows entry point: starts the dashboard server and shows it in its own window.

- Normal use (double-click AparatDownloader.exe): server + a desktop window (pywebview / Edge WebView2).
- If the window cannot be created, the dashboard opens in the default browser instead.
- Closing the window quits the app (downloads in progress can be resumed later with "retry").
- Starting it a second time just opens another window on the already running app.
- `--no-gui` only runs the server (useful for tests / background use).
"""
import json
import os
import socket
import sys
import threading
import time
import traceback
import urllib.request
import webbrowser
from pathlib import Path

PORT = 8765
URL = f"http://127.0.0.1:{PORT}"
APP_TITLE = "Aparat Downloader"


def log_file():
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "AparatDownloader"
    base.mkdir(parents=True, exist_ok=True)
    return base / "app.log"


def log(msg):
    try:
        with open(log_file(), "a", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S ") + msg + "\n")
    except OSError:
        pass


def message_box(text):
    if sys.platform.startswith("win"):
        import ctypes

        ctypes.windll.user32.MessageBoxW(0, text, APP_TITLE, 0x40)
    else:
        print(text)


def server_is_ours():
    try:
        with urllib.request.urlopen(URL + "/api/state", timeout=2) as r:
            return "jobs" in json.loads(r.read().decode("utf-8"))
    except Exception:  # noqa: BLE001
        return False


def port_in_use():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.settimeout(0.5)
        return s.connect_ex(("127.0.0.1", PORT)) == 0


def start_server():
    import app as dash  # imported here so a startup error can be reported nicely

    dash.init_background()
    threading.Thread(
        target=lambda: dash.app.run(host=dash.HOST, port=dash.PORT, threaded=True, use_reloader=False),
        daemon=True,
    ).start()
    for _ in range(100):  # wait up to 10 s
        if server_is_ours():
            return
        time.sleep(0.1)
    raise RuntimeError("The dashboard server did not start")


def wait_forever():
    while True:
        time.sleep(3600)


def open_window():
    try:
        import webview

        try:
            webview.settings["ALLOW_DOWNLOADS"] = True  # lets the "save" links in the library work
        except Exception:  # noqa: BLE001
            pass
        webview.create_window(APP_TITLE, URL, width=1180, height=860, min_size=(820, 600))
        webview.start()  # blocks until the window is closed
    except Exception:  # noqa: BLE001
        log("window failed, using the browser:\n" + traceback.format_exc())
        webbrowser.open(URL)
        message_box(
            "The dashboard was opened in your browser.\n"
            "To quit the app: Settings > Close server (inside the dashboard)."
        )
        wait_forever()
    os._exit(0)  # window closed -> stop the app


def main():
    try:
        if server_is_ours():
            log("existing instance found, only opening a window")
        elif port_in_use():
            message_box(f"Port {PORT} is used by another program.\nClose it and start the app again.")
            return
        else:
            start_server()
        if "--no-gui" in sys.argv:
            wait_forever()
        open_window()
    except Exception:  # noqa: BLE001
        log(traceback.format_exc())
        message_box(f"The app could not start.\nDetails: {log_file()}")
        sys.exit(1)


if __name__ == "__main__":
    main()
