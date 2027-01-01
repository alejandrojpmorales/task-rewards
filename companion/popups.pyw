"""Task Rewards popups for Windows.

Watches the tasks you complete in TickTick (the Windows app, the web or the
phone) through the Task Rewards app, and shows a small popup with the points
you won and how close the next reward is. Standard library only.
"""
import base64
import ctypes
import http.client
import io
import json
import math
import os
import queue
import random
import struct
import sys
import threading
import time
import tkinter as tk
import urllib.error
import urllib.request
import wave
import webbrowser
import winsound
from ctypes import wintypes
from datetime import date
from pathlib import Path

APP_URL = os.environ.get("TASK_REWARDS_URL", "https://task-rewards-snowy.vercel.app").rstrip("/")
DATA = Path(os.environ.get("TASK_REWARDS_DATA") or Path.home() / "TaskRewardsPopups")
CONFIG = DATA / "config.json"
CODE_PREFIX = "TRPOPUP1."
ACTIVE_EVERY, IDLE_EVERY = 5, 60      # seconds between checks: using TickTick / not
FULL_EVERY = 300                      # habits, focus and Forfeit change less often
QUIET_BATCH = 3                       # "some tasks": small ones are announced in threes

user32, kernel32 = ctypes.windll.user32, ctypes.windll.kernel32
user32.GetForegroundWindow.restype = wintypes.HWND
user32.GetParent.argtypes, user32.GetParent.restype = [wintypes.HWND], wintypes.HWND
user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
user32.SetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int, ctypes.c_long]
kernel32.OpenProcess.restype = wintypes.HANDLE
kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
kernel32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR,
                                                ctypes.POINTER(wintypes.DWORD)]


# ── Windows helpers ──────────────────────────────────────────────────────────
class Blob(ctypes.Structure):
    _fields_ = [("size", wintypes.DWORD), ("data", ctypes.POINTER(ctypes.c_char))]


def _dpapi(name: str, raw: bytes) -> bytes:
    buf = ctypes.create_string_buffer(raw, len(raw))
    src, out = Blob(len(raw), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char))), Blob()
    if not getattr(ctypes.windll.crypt32, name)(ctypes.byref(src), None, None, None, None, 0, ctypes.byref(out)):
        raise OSError(f"{name} failed")
    try:
        return ctypes.string_at(out.data, out.size)
    finally:
        kernel32.LocalFree(out.data)


def protect(text: str) -> str:
    """Encrypt so only this Windows user can read it."""
    return base64.b64encode(_dpapi("CryptProtectData", text.encode())).decode()


def unprotect(text: str) -> str:
    return _dpapi("CryptUnprotectData", base64.b64decode(text)).decode()


def ticktick_in_front() -> bool:
    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(user32.GetForegroundWindow(), ctypes.byref(pid))
    handle = kernel32.OpenProcess(0x1000, False, pid.value)   # QUERY_LIMITED_INFORMATION
    if not handle:
        return False
    try:
        size, path = wintypes.DWORD(1024), ctypes.create_unicode_buffer(1024)
        ok = kernel32.QueryFullProcessImageNameW(handle, 0, path, ctypes.byref(size))
        return bool(ok) and os.path.basename(path.value).lower() == "ticktick.exe"
    finally:
        kernel32.CloseHandle(handle)


def presenting() -> bool:
    """Full-screen app, game or presentation: never pop up over those."""
    state = ctypes.c_int()
    ctypes.windll.shell32.SHQueryUserNotificationState(ctypes.byref(state))
    return state.value in (2, 3, 4)


def chime(big: bool):
    notes = [523.25, 659.25, 783.99, 1046.5] if big else [659.25, 880]
    rate, step, out = 22050, 0.1, []
    for i in range(int(rate * (step * len(notes) + 0.35))):
        t, v = i / rate, 0.0
        for n, f in enumerate(notes):
            dt = t - n * step
            if dt >= 0:
                v += math.sin(2 * math.pi * f * dt) * math.exp(-7 * dt) * min(1, dt * 200)
        out.append(struct.pack("<h", int(max(-1, min(1, v * 0.16)) * 32767)))
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1), w.setsampwidth(2), w.setframerate(rate)
        w.writeframes(b"".join(out))
    try:
        winsound.PlaySound(buf.getvalue(), winsound.SND_MEMORY)
    except RuntimeError:
        pass


# ── Settings ─────────────────────────────────────────────────────────────────
def load_config() -> dict:
    cfg = {"mode": "some", "sound": True, "paused_on": ""}
    try:
        cfg.update(json.loads(CONFIG.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        pass
    return cfg


def save_config(cfg: dict):
    DATA.mkdir(parents=True, exist_ok=True)
    tmp = CONFIG.with_suffix(".tmp")
    tmp.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    tmp.replace(CONFIG)


# ── Talking to Task Rewards ──────────────────────────────────────────────────
class NeedsConnection(Exception):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None     # never carry the session to another address


class Api:
    def __init__(self, cfg: dict):
        self.cfg, self.cookie, self.saved_at = cfg, None, 0
        self.opener = urllib.request.build_opener(NoRedirect)
        try:
            self.cookie = unprotect(cfg["session"])
        except (KeyError, OSError, ValueError):
            pass

    def remember(self, cookie: str):
        self.cookie, self.saved_at = cookie, time.time()
        self.cfg["session"] = protect(cookie)
        save_config(self.cfg)

    def get(self, path: str) -> dict:
        if not self.cookie:
            raise NeedsConnection
        req = urllib.request.Request(APP_URL + path, headers={"Cookie": f"session={self.cookie}"})
        try:
            with self.opener.open(req, timeout=30) as res:
                body = json.loads(res.read())
                for header in res.headers.get_all("Set-Cookie") or []:
                    value = header.split(";", 1)[0]
                    # The app renews the session on every visit; keep the newest once a day
                    if value.startswith("session=") and len(value) > 8 and time.time() - self.saved_at > 86400:
                        self.remember(value[8:])
        except urllib.error.HTTPError as e:
            if e.code == 401:
                raise NeedsConnection from None
            raise
        if body.get("needs_reconnect"):
            raise NeedsConnection
        return body


# ── What to say ──────────────────────────────────────────────────────────────
CHEERS = ["Nice one!", "Done and dusted!", "That counts!", "Keep it rolling!", "Look at you go!",
          "One less thing!", "Well earned!"]


def fmt(n) -> str:
    return f"{float(n or 0):.1f}".removesuffix(".0")


def item_key(i: dict) -> str:
    return f"{i.get('type')}:{i.get('id') or i.get('title')}"


def is_big(i: dict) -> bool:
    return i.get("type") == "forfeit" or i.get("priority") == 5 or bool(i.get("tags")) and i.get("score", 0) >= 1.5


def treats(rewards: list) -> list:
    """Breaks are not rewards."""
    return sorted((r for r in rewards if r.get("category") != "break" and not r.get("unlock_minutes")),
                  key=lambda r: r["cost"])


class Tracker:
    """Compares each score with the previous one and decides what deserves a popup."""

    def __init__(self, cfg: dict):
        self.cfg, self.last, self.waiting = cfg, None, []

    def update(self, score: dict, rewards: list):
        prev, self.last = self.last, score
        if prev is None:
            return None                      # first look: what was done before is not news
        new_day = prev["date"] != score["date"]
        known = set() if new_day else {item_key(i) for i in prev["items"]}
        self.waiting = ([] if new_day else self.waiting) + [i for i in score["items"] if item_key(i) not in known]

        total, goal = score["today_total"], score["daily_goal"]
        before = 0 if new_day else prev["today_total"]
        quests = set() if new_day else {q["title"] for q in prev["quests"] if q["done"]}
        unlocked = [r for r in treats(rewards) if prev["balance"] < r["cost"] <= score["balance"]]
        headline = None
        if score["level"]["level"] > prev["level"]["level"]:
            headline = f"⭐ Level {score['level']['level']}: {score['level']['title']}!"
        elif unlocked:
            headline = f"{unlocked[-1].get('emoji') or '🎁'} You can get it now!"
        elif before < goal <= total:
            headline = "🎯 Daily goal reached!"
        else:
            for q in score["quests"]:
                if q["done"] and q["title"] not in quests:
                    headline = f"{q.get('icon') or '✅'} Quest complete!"
                    break

        if not self.waiting:
            return None
        if self.cfg["mode"] == "some" and not headline and len(self.waiting) < QUIET_BATCH \
                and not any(is_big(i) for i in self.waiting):
            return None
        items, self.waiting = self.waiting, []
        return self.message(items, score, rewards, headline, unlocked)

    @staticmethod
    def message(items, score, rewards, headline, unlocked) -> dict:
        points = sum(i.get("score", 0) for i in items) * (score.get("active_multiplier") or 1)
        names = [i.get("title") or "Task" for i in items]
        msg = {"big": bool(headline), "title": headline or random.choice(CHEERS), "points": f"+{fmt(points)}",
               "what": names[0] if len(names) == 1 else f"{names[0]} and {len(names) - 1} more",
               "balance": score["balance"]}
        left = score["daily_goal"] - score["today_total"]
        today = f"{fmt(score['today_total'])} pts today" + (f", {fmt(left)} to your goal" if left > 0 else ", goal reached")
        streak = score.get("streak") or 0
        msg["today"] = today + (f"  ·  🔥 {streak} days" if streak > 1 else "")
        options = treats(rewards)
        target = unlocked[-1] if unlocked else next((r for r in options if r["cost"] > score["balance"]), None)
        if target:
            name = f"{target.get('emoji') or '🎁'} {target['name']}"
            need = target["cost"] - score["balance"]
            msg["target"] = name if need <= 0 else f"{fmt(need)} pts to {name}"
            msg["progress"] = min(1, score["balance"] / target["cost"]) if target["cost"] else 1
        return msg


# ── Background checks ────────────────────────────────────────────────────────
class Watcher(threading.Thread):
    def __init__(self, api: Api, cfg: dict, out: queue.Queue):
        super().__init__(daemon=True)
        self.api, self.cfg, self.out = api, cfg, out
        self.wake, self.tracker = threading.Event(), Tracker(cfg)

    def run(self):
        seen, last_full, last_active, backoff, asked = None, 0, 0, 0, False
        while True:
            try:
                pulse = self.api.get("/api/companion/pulse")
                now = (pulse["date"], frozenset(pulse["ids"]))
                if now != seen or time.time() - last_full > FULL_EVERY:
                    score = self.api.get("/api/score")
                    rewards = self.api.get("/api/rewards")["rewards"]
                    seen, last_full = now, time.time()
                    msg = self.tracker.update(score, rewards)
                    if msg:
                        self.out.put(("popup", msg))
                backoff, asked = 0, False
            except NeedsConnection:
                if not asked:
                    self.out.put(("connect", None))
                    asked = True
                self.wake.wait()           # until a new code arrives
                self.wake.clear()
                continue
            except (OSError, ValueError, KeyError, http.client.HTTPException):   # offline, busy or an unexpected answer
                backoff = min(600, max(15, backoff * 2))
            due = time.time() + (backoff or IDLE_EVERY)
            while time.time() < due:
                if ticktick_in_front():
                    last_active = time.time()
                # Stay quick for a minute after leaving TickTick, so the sync has time to land
                if not backoff and time.time() - last_active < 60:
                    due = min(due, time.time() + ACTIVE_EVERY)
                if self.wake.wait(1):
                    self.wake.clear()
                    break


# ── Popup ────────────────────────────────────────────────────────────────────
BG, INK, MUTED, GOLD, TRACK, ACCENT = "#ffffff", "#27262c", "#5f5d66", "#8f5a0c", "#efe7d8", "#5b54d6"


class App:
    def __init__(self):
        self.cfg, self.queue = load_config(), queue.Queue()
        self.api = Api(self.cfg)
        self.watcher = Watcher(self.api, self.cfg, self.queue)
        self.root = tk.Tk()
        self.root.withdraw()
        self.scale = self.root.winfo_fpixels("1i") / 96
        self.win = self.connect_win = self.timer = None

    def px(self, n):
        return int(n * self.scale)

    def start(self):
        self.watcher.start()
        self.root.after(200, self.pump)
        self.root.mainloop()

    def pump(self):
        try:
            kind, msg = self.queue.get_nowait()
            if kind == "connect":
                self.ask_connection()
            elif self.cfg["paused_on"] != date.today().isoformat() and not presenting():
                self.popup(msg)
        except queue.Empty:
            pass
        self.root.after(300, self.pump)

    def text(self, parent, text, size, color=INK, bold=False, **kw):
        return tk.Label(parent, text=text, bg=BG, fg=color, anchor="w", justify="left",
                        font=("Segoe UI", size, "bold" if bold else "normal"), **kw)

    def close(self, *_):
        if self.timer:
            self.root.after_cancel(self.timer)
            self.timer = None
        if self.win:
            self.win.destroy()
            self.win = None

    def popup(self, msg):
        self.close()
        w = self.win = tk.Toplevel(self.root, bg="#d9d6cd")
        w.withdraw()
        w.overrideredirect(True)
        w.attributes("-topmost", True)
        box = tk.Frame(w, bg=BG, padx=self.px(18), pady=self.px(14))
        box.pack(padx=1, pady=1)
        wide = self.px(300)

        top = tk.Frame(box, bg=BG)
        top.pack(fill="x")
        self.text(top, msg["title"], 12, bold=True, wraplength=wide - self.px(70)).pack(side="left")
        self.text(top, msg["points"], 18, GOLD, True).pack(side="right")
        self.text(box, msg["what"], 10, MUTED, wraplength=wide).pack(fill="x", pady=(0, self.px(8)))
        if "balance" in msg:
            self.text(box, f"You have {fmt(msg['balance'])} points", 11, bold=True).pack(fill="x")
        if "target" in msg:
            bar = tk.Canvas(box, width=wide, height=self.px(8), bg=TRACK, highlightthickness=0)
            bar.pack(pady=self.px(6))
            bar.create_rectangle(0, 0, wide * msg["progress"], self.px(8), fill=GOLD, width=0)
            self.text(box, msg["target"], 10, wraplength=wide).pack(fill="x")
        foot = tk.Frame(box, bg=BG)
        foot.pack(fill="x", pady=(self.px(6), 0))
        self.text(foot, msg["today"], 9, MUTED).pack(side="left")
        menu = self.text(foot, "⋯", 12, MUTED, cursor="hand2")
        menu.pack(side="right")

        def bind(widget):
            if widget is not menu:
                widget.bind("<Button-1>", lambda e: (self.close(), webbrowser.open(APP_URL)))
            for child in widget.winfo_children():
                bind(child)
        bind(w)
        menu.bind("<Button-1>", self.menu)

        w.update_idletasks()
        area = wintypes.RECT()
        user32.SystemParametersInfoW(48, 0, ctypes.byref(area), 0)   # screen without the taskbar
        gap = self.px(16)
        w.geometry(f"+{area.right - w.winfo_reqwidth() - gap}+{area.bottom - w.winfo_reqheight() - gap}")
        # Never take the keyboard away from what you are typing in
        hwnd = user32.GetParent(w.winfo_id()) or w.winfo_id()
        user32.SetWindowLongW(hwnd, -20, user32.GetWindowLongW(hwnd, -20) | 0x08000000 | 0x80)
        w.deiconify()
        if self.cfg["sound"]:
            threading.Thread(target=chime, args=(msg["big"],), daemon=True).start()
        self.timer = self.root.after(10000 if msg["big"] else 6500, self.close)

    def menu(self, event):
        if self.timer:
            self.root.after_cancel(self.timer)
        self.timer = self.root.after(30000, self.close)

        def put(key, value):
            self.cfg[key] = value
            save_config(self.cfg)
            self.close()
        m = tk.Menu(self.root, tearoff=0)
        mode = tk.StringVar(value=self.cfg["mode"])
        m.add_radiobutton(label="Popups for some tasks", variable=mode, value="some", command=lambda: put("mode", "some"))
        m.add_radiobutton(label="Popups for every task", variable=mode, value="all", command=lambda: put("mode", "all"))
        m.add_separator()
        m.add_command(label="Turn sound off" if self.cfg["sound"] else "Turn sound on",
                      command=lambda: put("sound", not self.cfg["sound"]))
        m.add_command(label="Pause for today", command=lambda: put("paused_on", date.today().isoformat()))
        m.add_separator()
        m.add_command(label="Quit Task Rewards popups", command=self.root.destroy)
        m.tk_popup(event.x_root, event.y_root)

    # ── Connecting ──
    def ask_connection(self):
        if self.connect_win:
            return
        w = self.connect_win = tk.Toplevel(self.root, bg=BG, padx=self.px(24), pady=self.px(20))
        w.title("Task Rewards popups")
        w.resizable(False, False)
        self.text(w, "Connect your Task Rewards account", 13, bold=True).pack(fill="x")
        self.text(w, "Open Task Rewards, go to Settings and choose “Copy connection code”.\n"
                     "This window picks the code up by itself.", 10, MUTED).pack(fill="x", pady=self.px(10))
        tk.Button(w, text="Open Task Rewards", bg=ACCENT, fg="#ffffff", relief="flat", padx=self.px(14), pady=self.px(6),
                  font=("Segoe UI", 10, "bold"), command=lambda: webbrowser.open(APP_URL + "/?popups=1")).pack(anchor="w")
        w.protocol("WM_DELETE_WINDOW", self.root.destroy)
        self.watch_clipboard()

    def watch_clipboard(self):
        try:
            code = self.root.clipboard_get().strip()
        except tk.TclError:
            code = ""
        if code.startswith(CODE_PREFIX):
            self.root.clipboard_clear()
            self.api.remember(code[len(CODE_PREFIX):])
            self.connect_win.destroy()
            self.connect_win = None
            self.watcher.wake.set()
            self.popup({"big": False, "title": "Connected!", "points": "✓", "today": "",
                        "what": "Complete a task in TickTick to see your points here."})
            return
        self.root.after(700, self.watch_clipboard)


if __name__ == "__main__":
    mutex = kernel32.CreateMutexW(None, False, "TaskRewardsPopups")
    if kernel32.GetLastError() == 183:      # already running
        sys.exit()
    ctypes.windll.shcore.SetProcessDpiAwareness(1)
    App().start()
