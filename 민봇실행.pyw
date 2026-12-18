"""Launch the local Discord bot without storing its token."""
import os
from pathlib import Path
import subprocess
import sys
import threading
import re
import tkinter as tk
from tkinter import ttk

base = Path(__file__).resolve().parent
project = base
status = project / ".localdeps" / "local-status.txt"
window = tk.Tk()
window.title("민봇 · 로컬 실행")
window.geometry("540x250")
window.attributes("-topmost", True)
window.after(1500, lambda: window.attributes("-topmost", False))
ttk.Label(window, text="민봇 Discord 토큰  ·  1583421239026786367").pack(pady=10)
field = ttk.Entry(window, show="●", width=58)
field.pack()
field.focus_set()
ttk.Label(window, text="토큰은 저장하지 않습니다. 기존 호스팅 서버를 먼저 중지하세요.").pack(pady=6)
message = tk.StringVar()
ttk.Label(window, textvariable=message).pack()
detail = tk.StringVar()
ttk.Label(window, textvariable=detail, wraplength=500).pack()
process = None
events = []


def report(value):
    message.set(value)
    status.write_text(value, encoding="utf-8")


def stop():
    global process
    if process and process.poll() is None:
        try:
            process.stdin.write(b"stop\n")
            process.stdin.flush()
            process.wait(timeout=10)
        except (OSError, subprocess.TimeoutExpired):
            if process.poll() is None:
                process.terminate()
                process.wait()
    process = None
    button.configure(text="실행")
    field.configure(state="normal")
    report("중지됨")


def monitor():
    if process is None:
        return
    data = " ".join(events)
    if process.poll() is not None:
        stop()
        report("로그인 실패 · 토큰 확인 필요" if "LoginFailure" in data else "실행 종료")
        detail.set(data[-100:])
        return
    if "Logged in as" in data and "온라인" not in message.get():
        sync = next((e for e in events if e.startswith("Slash sync")), "")
        report("온라인 · 이 창을 닫으면 봇이 종료됩니다. " + sync)
    if events:
        detail.set(events[-1])
    window.after(1000, monitor)


def observe(child, records):
    for raw in child.stdout:
        line = raw.decode("utf-8", "replace")
        sync = re.search(r"Slash sync: \d+ commands|Slash sync failed", line)
        if sync:
            records.append(sync[0])
        for event in ("Logged in as", "LoginFailure", "PrivilegedIntentsRequired",
                      "ModuleNotFoundError", "Application ID mismatch"):
            if event in line and event not in records:
                records.append(event)
        if "musicbot: Audio:" in line:
            safe = re.sub(r"https?://\S+", "[주소]", line.split("musicbot: ", 1)[1])
            if len(records) < 500:
                records.append(safe.strip())


def start():
    global process, events
    if process is not None:
        stop()
        return
    token = field.get().strip() or os.environ.pop("MINBOT_SESSION_TOKEN", "")
    field.delete(0, tk.END)
    if not token:
        report("민봇의 현재 토큰을 입력해 주세요.")
        return
    env = dict(os.environ, DISCORD_TOKEN=token, APPLICATION_ID="1583421239026786367",
               PYTHONPATH=str(project / ".localdeps"), PYTHONIOENCODING="utf-8",
               BOT_VOLUME_DB="-9", MINBOT_VERIFY_YOUTUBE="1", MINBOT_LAUNCHER="1")
    events = []
    detail.set("")
    process = subprocess.Popen(
        [str(Path(sys.executable).with_name("python.exe")), "-u", "bot.py"],
        cwd=project, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        stdin=subprocess.PIPE, creationflags=subprocess.CREATE_NO_WINDOW,
    )
    threading.Thread(target=observe, args=(process, events), daemon=True).start()
    field.configure(state="disabled")
    button.configure(text="중지")
    report("로그인 중")
    window.after(1000, monitor)


status.parent.mkdir(exist_ok=True)
button = ttk.Button(window, text="실행", command=start)
button.pack(pady=10)
field.bind("<Return>", lambda event: start())
window.protocol("WM_DELETE_WINDOW", lambda: (stop(), window.destroy()))
report("토큰 입력 대기 중")
if os.environ.get("MINBOT_SESSION_TOKEN"):
    window.after(100, start)
window.mainloop()
