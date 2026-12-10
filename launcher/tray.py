"""Windows tray entry point, packaged by scripts/build-windows.ps1."""
import ctypes
import json
import os
import re
import socket
import subprocess
import sys
import time
import webbrowser
from ctypes import wintypes
from pathlib import Path
from threading import Thread
from urllib.error import URLError
from urllib.request import ProxyHandler, Request, build_opener

import uvicorn
from dotenv import load_dotenv
from PIL import Image, ImageDraw

from backend import __version__
from backend.database import APP_DIRECTORY, app_data_directory
from launcher.app_update import (
    RELEASE_EXE, RENAME_PREFIX, TrayUpdater, apply_update, clean_finished_updates, finish_exe_rename,
    launch_with_release_name,
)

TITLE = "Prospero Library"
REG_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
REG_VALUE = "ProsperoLibrary"
LOCAL_HTTP = build_opener(ProxyHandler({}))


def data_directory():
    load_dotenv(APP_DIRECTORY / ".env")
    return app_data_directory()


def tray_icon():
    image = Image.new("RGBA", (64, 64))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((1, 1, 62, 62), radius=14, fill="#e7b772")
    draw.rounded_rectangle((14, 22, 49, 48), radius=4, outline="#1d1915", width=4)
    draw.rounded_rectangle((12, 15, 51, 25), radius=3, outline="#1d1915", width=4)
    draw.line((27, 33, 37, 33), fill="#1d1915", width=4)
    return image


def notify_error(message):
    ctypes.windll.user32.MessageBoxW(None, str(message), TITLE, 0x10)


def wait_health(base, thread=None, *, process=None, version=None, timeout=10):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if (thread is not None and not thread.is_alive()) or (process is not None and process.poll() is not None):
            return False
        try:
            with LOCAL_HTTP.open(base + "/api/health", timeout=.5) as response:
                health = json.load(response)
                if health.get("app") == "prospero-library" and (version is None or health.get("version") == version):
                    return True
        except (OSError, ValueError):
            pass
        time.sleep(.17)
    return False


def autostart():
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
            return bool(winreg.QueryValueEx(key, REG_VALUE)[0])
    except FileNotFoundError:
        return False


def toggle_start(icon, _, executable):
    import winreg
    try:
        with winreg.CreateKey(winreg.HKEY_CURRENT_USER, REG_KEY) as key:
            if autostart():
                winreg.DeleteValue(key, REG_VALUE)
            else:
                winreg.SetValueEx(key, REG_VALUE, 0, winreg.REG_SZ, f'"{executable}" --background')
    except OSError:
        notify_error("Не удалось изменить автозапуск")
    icon.update_menu()


def retarget_autostart(previous, destination):
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, REG_KEY, 0, winreg.KEY_READ | winreg.KEY_SET_VALUE) as key:
            value, kind = winreg.QueryValueEx(key, REG_VALUE)
            command = re.fullmatch(r'"([^"]+)"\s+--background', value, re.IGNORECASE) if isinstance(value, str) else None
            if command and Path(command[1]).resolve() == previous:
                winreg.SetValueEx(key, REG_VALUE, 0, kind, f'"{destination}" --background')
    except FileNotFoundError:
        pass


# Only shortcuts whose target is the exact previous EXE are touched.
RETARGET_SHORTCUTS = r"""
$previous = $env:PROSPERO_PREVIOUS_EXE
$destination = $env:PROSPERO_CURRENT_EXE
$shell = New-Object -ComObject WScript.Shell -ErrorAction Stop
$filesystem = New-Object -ComObject Scripting.FileSystemObject -ErrorAction Stop
$shortPrevious = $filesystem.GetFile($previous).ShortPath
$folders = @(
    [Environment]::GetFolderPath('DesktopDirectory'),
    [Environment]::GetFolderPath('Startup'),
    [IO.Path]::GetDirectoryName($previous),
    (Join-Path $env:APPDATA 'Microsoft\Internet Explorer\Quick Launch\User Pinned\TaskBar')
)
$links = @(
    foreach ($folder in ($folders | Where-Object { $_ } | Select-Object -Unique)) {
        Get-ChildItem -LiteralPath $folder -Filter '*.lnk' -File -ErrorAction SilentlyContinue
    }
    Get-ChildItem -LiteralPath ([Environment]::GetFolderPath('Programs')) -Filter '*.lnk' -File -Recurse -ErrorAction SilentlyContinue
)
foreach ($file in $links) {
    $link = $shell.CreateShortcut($file.FullName)
    $target = $link.TargetPath
    if ($target -ne $previous -and (!$filesystem.FileExists($target) -or
            $filesystem.GetFile($target).ShortPath -ne $shortPrevious)) { continue }
    $link.TargetPath = $destination
    if ($link.IconLocation -match ('^' + [regex]::Escape($target) + '(,\s*-?\d+)$')) {
        $link.IconLocation = $destination + $Matches[1]
    }
    $link.Save()
}
"""


def retarget_launchers(previous, destination):
    try:
        retarget_autostart(previous, destination)
    finally:
        powershell = Path(os.environ["SystemRoot"], "System32", "WindowsPowerShell", "v1.0", "powershell.exe")
        subprocess.run([powershell, "-NoProfile", "-NonInteractive", "-Command", RETARGET_SHORTCUTS],
                       env={**os.environ, "PROSPERO_PREVIOUS_EXE": str(previous),
                            "PROSPERO_CURRENT_EXE": str(destination)}, timeout=15, check=True,
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       creationflags=subprocess.CREATE_NO_WINDOW)


def mutex():
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    create = kernel.CreateMutexW
    create.argtypes = (ctypes.c_void_p, wintypes.BOOL, wintypes.LPCWSTR)
    create.restype = wintypes.HANDLE
    user = re.sub(r"\W", "_", os.environ.get("USERNAME", "User"))
    handle = create(None, False, "Local\\ProsperoLibrary-" + user)
    error = ctypes.get_last_error()
    if not handle:
        raise ctypes.WinError(error)
    close = kernel.CloseHandle
    close.argtypes = (wintypes.HANDLE,)
    close.restype = wintypes.BOOL
    return handle, error == 183, close


def tray_menu(pystray, shutdown, base, directory, updater):
    def open_page(path=""):
        return lambda *_: webbrowser.open(base + path)

    def open_logs(*_):
        os.startfile(str(directory / "logs"))

    def start_job(path, payload=None):
        def launch(*_):
            def request():
                try:
                    query = Request(base + "/api/" + path, data=payload, method="POST",
                                    headers={"Content-Type": "application/json"})
                    with LOCAL_HTTP.open(query, timeout=3):
                        pass
                except URLError as error:
                    if getattr(error, "code", None) != 409:
                        notify_error("Не удалось запустить операцию")
                        return
                webbrowser.open(base + "/?job=1")
            Thread(target=request, daemon=True).start()
        return launch

    item = pystray.MenuItem
    return pystray.Menu(
        item("Открыть библиотеку", open_page(), default=True),
        item("Сканировать коллекцию", start_job("scan", b'{"force":false}')),
        item("Проверить обновления игр", start_job("updates")),
        item("Настройки", open_page("/settings")),
        item("Журнал работы", open_logs),
        item("Запускать вместе с Windows", lambda icon, item: toggle_start(icon, item, updater.target),
             checked=lambda _: autostart(), enabled=updater is not None),
        item("Выход", lambda *_: shutdown()),
    )


def run_tray(rename=None):
    import pystray
    directory = data_directory()
    port = int(os.getenv("PROSPERO_PORT", "8000"))
    if not 1 <= port <= 65535:
        raise ValueError("PROSPERO_PORT должен быть от 1 до 65535")
    base = f"http://127.0.0.1:{port}"
    handle, already_running, close = mutex()
    try:
        if already_running:
            if wait_health(base):
                webbrowser.open(base)
            else:
                notify_error("Запущенный экземпляр не отвечает по настроенному адресу")
            return

        from backend.main import create_app
        if getattr(sys, "frozen", False):
            clean_finished_updates(APP_DIRECTORY)

        def shutdown():
            server.should_exit = True
            icon.stop()

        updater = TrayUpdater(Path(sys.executable).resolve(), directory / "library.db", port, shutdown) \
            if getattr(sys, "frozen", False) else None
        # Pass the same listening socket to Uvicorn so the port stays reserved.
        with socket.socket() as listener:
            listener.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            try:
                listener.bind(("127.0.0.1", port))
                listener.listen(64)
            except OSError as error:
                raise RuntimeError(f"Порт {port} занят. Измените PROSPERO_PORT в .env.") from error
            app = create_app(directory, app_updater=updater)
            server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port,
                                log_config=None, access_log=False, proxy_headers=False, timeout_graceful_shutdown=15))
            icon = pystray.Icon("prospero-library", tray_icon(), TITLE, tray_menu(pystray, shutdown, base, directory, updater))
            runner = Thread(target=server.run, kwargs={"sockets": [listener]}, name="prospero-http", daemon=True)
            runner.start()
            try:
                if not wait_health(base, runner):
                    raise RuntimeError("Локальный сервер не запустился. Проверьте каталог данных и журнал.")
                if rename is not None:
                    previous, parent_pid, stage = rename
                    Thread(target=finish_exe_rename, args=(stage, previous, updater.target, parent_pid, retarget_launchers),
                           name="prospero-exe-rename", daemon=True).start()
                if "--background" not in sys.argv:
                    webbrowser.open(base)
                icon.run()
            finally:
                server.should_exit = True
                runner.join(timeout=65)
    finally:
        close(handle)


def run_packaged():
    arguments = sys.argv[1:]
    if len(arguments) == 6 and arguments[0] == "--apply-update":
        apply_update(*arguments[1:], wait_health)
        return
    current = Path(sys.executable).resolve()
    if len(arguments) >= 4 and arguments[0] == "--finish-exe-rename":
        previous, parent_pid, stage = Path(arguments[1]).resolve(), int(arguments[2]), Path(arguments[3]).resolve()
        if (previous.parent != current.parent or stage.parent != current.parent or previous == current
                or not RELEASE_EXE.fullmatch(previous.name) or not stage.name.startswith(RENAME_PREFIX)):
            raise ValueError("Некорректное расположение файлов Prospero.")
        run_tray((previous, parent_pid, stage))
    elif not launch_with_release_name(current, __version__, arguments):
        run_tray()


if __name__ == "__main__":
    if os.name != "nt":
        raise SystemExit("Запускатор трея предназначен для Windows")
    try:
        if getattr(sys, "frozen", False):
            run_packaged()
        else:
            run_tray()
    except Exception as error:
        notify_error(error)
        raise SystemExit(1)
