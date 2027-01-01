"""SIMUST desktop launcher.

Double-click SIMUST.exe to start the lab server. Android and web apps can then
manage tests. Closing this window stops the lab widgets and background services.
Opening it again resets those services and starts clean.
"""

from __future__ import annotations

import os
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
import webbrowser
from typing import Optional

PORT = int(os.environ.get("SIMUST_PORT", "8000"))
HOST_URL = f"http://127.0.0.1:{PORT}"
OPERATOR_URL = os.environ.get("SIMUST_OPERATOR_URL", "https://my.simust.com/operator")
DEFAULT_HOME = r"C:\Users\siama\Documents\simust"
DEFAULT_PYTHON = r"C:\Users\siama\AppData\Local\Programs\Python\Python311\python.exe"
DEFAULT_PLAYER_DIR = r"C:\Users\siama\Documents\simust_player"
LAB_SCRIPT_NAMES = (
    "smart_simust_player.py",
    "simust_realtime.py",
    "play_results_video.py",
    "waiting.py",
    "simust_gazebo.py",
    "capture_camera_snapshot.py",
    "screen_offset_gui.py",
    "rtsp.py",
)
LAB_WINDOW_TITLES = (
    "Smart Player*",
    "SIMUST REALTIME*",
    "SIMUST REALTIME - Camera Feed*",
    "python",
)


def _resource_path(name: str) -> str:
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))
    return os.path.join(base, name)


def find_home() -> str:
    candidates = []
    env = (os.environ.get("SIMUST_HOME") or "").strip()
    if env:
        candidates.append(env)
    if getattr(sys, "frozen", False):
        exe_dir = os.path.dirname(os.path.abspath(sys.executable))
        marker = os.path.join(exe_dir, "simust_home.txt")
        if os.path.isfile(marker):
            try:
                with open(marker, "r", encoding="utf-8") as handle:
                    marked = handle.read().strip().strip('"')
                if marked:
                    candidates.append(marked)
            except OSError:
                pass
        candidates.append(exe_dir)
    else:
        candidates.append(os.path.dirname(os.path.abspath(__file__)))
    candidates.append(DEFAULT_HOME)
    for path in candidates:
        if path and os.path.isfile(os.path.join(path, "app.py")):
            return os.path.abspath(path)
    raise FileNotFoundError(
        "SIMUST folder with app.py was not found. Set SIMUST_HOME to the project folder."
    )


def find_python() -> str:
    env = (os.environ.get("SIMUST_PYTHON") or "").strip().strip('"')
    candidates = [env, DEFAULT_PYTHON]
    for name in ("python.exe", "python"):
        found = _which(name)
        if found:
            candidates.append(found)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    raise FileNotFoundError("Python was not found. Install Python 3.11 or set SIMUST_PYTHON.")


def _which(name: str) -> Optional[str]:
    paths = (os.environ.get("PATH") or "").split(os.pathsep)
    for folder in paths:
        candidate = os.path.join(folder, name)
        if os.path.isfile(candidate):
            return candidate
    return None


def port_open(port: int = PORT) -> bool:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(0.4)
    try:
        return sock.connect_ex(("127.0.0.1", port)) == 0
    except OSError:
        return False
    finally:
        sock.close()


def server_ready(timeout: float = 1.5) -> bool:
    try:
        with urllib.request.urlopen(HOST_URL + "/lab-link", timeout=timeout) as resp:
            return 200 <= int(resp.status) < 500
    except (urllib.error.URLError, TimeoutError, OSError):
        return False


def player_dir() -> str:
    env = (os.environ.get("SIMUST_PLAYER_DIRECTORY") or "").strip()
    return env or DEFAULT_PLAYER_DIR


def _norm_cmd(value: str) -> str:
    return str(value or "").replace("/", "\\").lower()


def command_is_lab_service(command: str, home: str, name: str = "") -> bool:
    """True for the lab server, display widgets, camera, and their ffmpeg writers."""
    cmd = _norm_cmd(command)
    home_key = _norm_cmd(home).rstrip("\\")
    image = str(name or "").strip().lower()
    if not cmd:
        return False
    if image in ("ffmpeg.exe", "ffmpeg") or cmd.endswith("ffmpeg.exe") or "\\ffmpeg.exe" in cmd or cmd.startswith("ffmpeg "):
        return "simust_realtime_recordings" in cmd or "simust_player" in cmd
    if "app.py" in cmd and home_key and home_key in cmd:
        return True
    if home_key and home_key in cmd and any(script in cmd for script in LAB_SCRIPT_NAMES):
        return True
    # A leftover heartbeat helper can keep the VPS "Lab online" after SIMUST closes.
    if "_tmp_lab_heartbeat.py" in cmd and (not home_key or home_key in cmd):
        return True
    return any(script in cmd for script in LAB_SCRIPT_NAMES if script != "waiting.py")


def list_lab_processes(home: str) -> list:
    """Return (pid, name, command) for lab services that are still running."""
    rows = []
    if os.name != "nt":
        return rows
    try:
        result = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-Command",
                "Get-CimInstance Win32_Process | "
                "Select-Object ProcessId,Name,CommandLine | ConvertTo-Json -Compress",
            ],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return rows
    raw = (result.stdout or "").strip()
    if not raw:
        return rows
    try:
        import json
        data = json.loads(raw)
    except Exception:
        return rows
    if isinstance(data, dict):
        data = [data]
    my_pid = os.getpid()
    for item in data or []:
        if not isinstance(item, dict):
            continue
        try:
            pid = int(item.get("ProcessId") or 0)
        except (TypeError, ValueError):
            continue
        if pid <= 0 or pid == my_pid:
            continue
        name = str(item.get("Name") or "")
        command = str(item.get("CommandLine") or "")
        if command_is_lab_service(command, home, name):
            rows.append((pid, name, command))
    return rows


def _taskkill_pid(pid: int) -> None:
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            text=True,
            timeout=15,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass


def _taskkill_window_titles() -> None:
    if os.name != "nt":
        return
    for title in LAB_WINDOW_TITLES:
        # Bare "python" would close unrelated consoles. Only sweep SIMUST titles.
        if title == "python":
            continue
        try:
            subprocess.run(
                ["taskkill", "/F", "/FI", f"WINDOWTITLE eq {title}"],
                capture_output=True,
                timeout=8,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
        except Exception:
            pass


def clear_lab_runtime_files() -> None:
    """Drop leftover play state so the next launch does not resume a dead session."""
    folder = player_dir()
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError:
        return
    writes = {
        "pause.txt": "false",
        "playback_status.json": (
            '{"state":"idle","message":"Ready for the next test","paused":false,'
            '"fields":{"A":"idle","B":"idle"}}'
        ),
        "image_action_cue.json": (
            '{"active":false,"force_end":true,"seq":0,"fields":{},"timestamp":0}'
        ),
    }
    for name, text in writes.items():
        path = os.path.join(folder, name)
        try:
            with open(path, "w", encoding="utf-8") as handle:
                handle.write(text)
        except OSError:
            pass
    lock_path = os.path.join(folder, "realtime_operator_lock.json")
    try:
        if os.path.isfile(lock_path):
            os.remove(lock_path)
    except OSError:
        pass


def notify_lab_offline() -> None:
    """Ask the live lab server to publish Lab offline before the process is killed."""
    if not server_ready(timeout=1.2):
        return
    try:
        req = urllib.request.Request(
            HOST_URL + "/lab-offline-notify",
            data=b"{}",
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        with urllib.request.urlopen(req, timeout=4) as resp:
            resp.read()
    except Exception:
        pass


def reset_lab_services(home: str) -> int:
    """Kill lab server, camera, player widgets, and recording helpers."""
    notify_lab_offline()
    killed = 0
    seen = set()
    for pid, _name, _command in list_lab_processes(home):
        if pid in seen:
            continue
        seen.add(pid)
        _taskkill_pid(pid)
        killed += 1
    for pid in pids_on_port():
        try:
            pid_i = int(pid)
        except (TypeError, ValueError):
            continue
        if pid_i in seen or pid_i == os.getpid():
            continue
        command = ""
        name = ""
        for lab_pid, lab_name, lab_command in list_lab_processes(home):
            if lab_pid == pid_i:
                command = lab_command
                name = lab_name
                break
        if command_is_lab_service(command, home, name) or (
            not command and home and os.path.isfile(os.path.join(home, "app.py")) and not server_ready(timeout=0.6)
        ):
            # Empty command line: only drop a dead lab listener, not an unknown healthy server.
            if command or not server_ready(timeout=0.6):
                _taskkill_pid(pid_i)
                seen.add(pid_i)
                killed += 1
    _taskkill_window_titles()
    clear_lab_runtime_files()
    deadline = time.time() + 8
    while time.time() < deadline and port_open():
        time.sleep(0.2)
    return killed


def pids_on_port(port: int = PORT) -> list:
    pids = []
    try:
        result = subprocess.run(
            ["netstat", "-ano"],
            capture_output=True,
            text=True,
            timeout=10,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        return pids
    seen = set()
    for line in (result.stdout or "").splitlines():
        if f":{port}" not in line or "LISTENING" not in line.upper():
            continue
        pid = line.split()[-1]
        if pid.isdigit() and pid not in seen:
            seen.add(pid)
            pids.append(pid)
    return pids


class SimustDesktop:
    def __init__(self) -> None:
        self.home = find_home()
        self.python = find_python()
        self.proc: Optional[subprocess.Popen] = None
        self.started_here = False
        self.log_path = os.path.join(self.home, "simust_desktop.log")
        self._log_handle = None

    def ensure_running(self) -> str:
        # Every launch is a clean start: stop leftover widgets, camera, and server.
        reset_lab_services(self.home)
        if port_open() and not server_ready(timeout=1.5):
            return "Port 8000 is still busy after reset. Close the other program and start again."
        self._start_server()
        deadline = time.time() + 45
        while time.time() < deadline:
            if self.proc is not None and self.proc.poll() is not None:
                return "SIMUST stopped during startup. See simust_desktop.log."
            if server_ready():
                return "SIMUST is running. Android and web apps can manage tests."
            time.sleep(0.4)
        return "SIMUST is still starting. Keep this window open and try the apps in a moment."

    def _start_server(self) -> None:
        os.makedirs(self.home, exist_ok=True)
        self._log_handle = open(self.log_path, "a", encoding="utf-8")
        self._log_handle.write(f"\n--- start {time.strftime('%Y-%m-%d %H:%M:%S')} ---\n")
        self._log_handle.flush()
        env = os.environ.copy()
        env.pop("SIMUST_PUBLIC_MODE", None)
        env["SIMUST_HOST"] = env.get("SIMUST_HOST") or "0.0.0.0"
        env["SIMUST_PORT"] = str(PORT)
        flags = 0
        if os.name == "nt":
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            flags |= getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        self.proc = subprocess.Popen(
            [self.python, os.path.join(self.home, "app.py")],
            cwd=self.home,
            env=env,
            stdout=self._log_handle,
            stderr=subprocess.STDOUT,
            stdin=subprocess.DEVNULL,
            creationflags=flags,
        )
        self.started_here = True

    def stop_server(self) -> None:
        reset_lab_services(self.home)
        if self.proc is not None:
            try:
                self.proc.wait(timeout=8)
            except Exception:
                pass
        if self._log_handle is not None:
            try:
                self._log_handle.close()
            except Exception:
                pass
            self._log_handle = None
        self.started_here = False
        self.proc = None


def run_ui() -> None:
    import tkinter as tk
    from tkinter import messagebox

    app = SimustDesktop()
    root = tk.Tk()
    root.title("SIMUST")
    root.configure(bg="#000000")
    root.geometry("520x560")
    root.minsize(460, 500)
    icon = _resource_path("simust.ico")
    if not os.path.isfile(icon):
        icon = os.path.join(app.home, "assets", "simust.ico")
    if os.path.isfile(icon):
        try:
            root.iconbitmap(icon)
        except Exception:
            pass

    logo_path = _resource_path("logo.png")
    if not os.path.isfile(logo_path):
        logo_path = os.path.join(app.home, "logo.png")
    logo_img = None
    if os.path.isfile(logo_path):
        try:
            logo_img = tk.PhotoImage(file=logo_path)
            factor = max(1, int(logo_img.width() / 280))
            if factor > 1:
                logo_img = logo_img.subsample(factor, factor)
            tk.Label(root, image=logo_img, bg="#000000").pack(pady=(22, 8))
        except Exception:
            logo_img = None
    if logo_img is None:
        tk.Label(
            root,
            text="SIMUST",
            fg="#ffffff",
            bg="#000000",
            font=("Segoe UI", 28, "bold"),
        ).pack(pady=(28, 8))

    status = tk.StringVar(value="Starting SIMUST…")
    tk.Label(
        root,
        textvariable=status,
        fg="#ffffff",
        bg="#000000",
        font=("Segoe UI", 12),
        wraplength=460,
        justify="center",
    ).pack(padx=24, pady=(8, 6))
    tk.Label(
        root,
        text="Use the Android app or the web apps to manage tests.\nClosing this window stops the lab and all background widgets.",
        fg="#c8c8c8",
        bg="#000000",
        font=("Segoe UI", 10),
        justify="center",
    ).pack(padx=24, pady=(0, 16))

    def set_status(text: str) -> None:
        status.set(text)

    def boot() -> None:
        try:
            message = app.ensure_running()
        except Exception as exc:
            message = str(exc)
        root.after(0, lambda: set_status(message))

    def open_operator() -> None:
        webbrowser.open(OPERATOR_URL)

    def stop_and_close() -> None:
        status.set("Stopping SIMUST and background widgets…")
        root.update_idletasks()
        app.stop_server()
        root.destroy()

    def on_close() -> None:
        stop_and_close()

    buttons = tk.Frame(root, bg="#000000")
    buttons.pack(pady=8)
    tk.Button(
        buttons,
        text="Open operator",
        command=open_operator,
        bg="#ffffff",
        fg="#000000",
        font=("Segoe UI", 11, "bold"),
        relief="flat",
        padx=16,
        pady=6,
    ).pack(side="left", padx=8)
    tk.Button(
        buttons,
        text="Stop SIMUST",
        command=stop_and_close,
        bg="#222222",
        fg="#ffffff",
        font=("Segoe UI", 11),
        relief="flat",
        padx=16,
        pady=6,
    ).pack(side="left", padx=8)

    root.protocol("WM_DELETE_WINDOW", on_close)
    threading.Thread(target=boot, daemon=True, name="simust-desktop-boot").start()
    root.mainloop()
    # Keep a reference so Tk does not garbage-collect the logo.
    root._logo_img = logo_img  # type: ignore[attr-defined]


def main() -> int:
    if "--reset" in sys.argv:
        home = find_home()
        killed = reset_lab_services(home)
        print(f"reset_killed={killed}")
        print(f"port_open={port_open()}")
        return 0
    if "--check" in sys.argv:
        home = find_home()
        python = find_python()
        print(f"home={home}")
        print(f"python={python}")
        print(f"ready={server_ready()}")
        return 0
    run_ui()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
