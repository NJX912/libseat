#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""我去图书馆 抢座 — 桌面界面。

开机后打开本程序，设置抢座时间，点「开始等待」即可。
依赖: 标准库 tkinter + requests。
"""
import json
import logging
import queue
import sys
import threading
import time
import tkinter as tk
from datetime import datetime, time as dtime
from tkinter import messagebox, ttk
from tkinter.scrolledtext import ScrolledText

import bot

try:
    sys.stdout.reconfigure(encoding="utf-8")
except Exception:
    pass

log = logging.getLogger("libseat")


# ---------------------------------------------------------------- helpers

def load_cfg():
    path = bot.HERE / "config.json"
    if not path.exists():
        src = bot.HERE / "config.example.json"
        path.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    return json.loads(path.read_text(encoding="utf-8"))


def save_cfg(cfg):
    (bot.HERE / "config.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def prefs_to_text(prefs):
    lines = []
    for p in prefs or []:
        m = (p.get("mode") or "").lower()
        if m == "names":
            lines += [f"seat:{v}" for v in p.get("values") or []]
        elif m == "regex":
            lines.append(f"regex:{p.get('pattern', '')}")
        elif m == "any":
            lines.append("any")
    return "\n".join(lines)


def parse_prefs(text):
    prefs = []
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        low = s.lower()
        if low == "any":
            prefs.append({"mode": "any"})
        elif low.startswith("seat:"):
            prefs.append({"mode": "names", "values": [s[5:].strip()]})
        elif low.startswith("regex:"):
            prefs.append({"mode": "regex", "pattern": s[6:].strip()})
    return prefs


def fmt_secs(rem):
    if rem is None:
        return "--"
    if rem <= 0:
        return "00:00.0"
    m, s = divmod(rem, 60)
    return f"{int(m):02d}:{s:04.1f}"


class QueueLogHandler(logging.Handler):
    def __init__(self, q):
        super().__init__()
        self.q = q
        self.setFormatter(logging.Formatter("%(asctime)s  %(message)s", "%H:%M:%S"))

    def emit(self, record):
        try:
            self.q.put(("log", self.format(record)))
        except Exception:
            pass


# ---------------------------------------------------------------- app

class App:
    def __init__(self, root):
        self.root = root
        self.q = queue.Queue()
        self.stop = threading.Event()
        self.busy = False
        self.cfg = load_cfg()
        self.cookie_file = bot.HERE / self.cfg.get("cookie_file", "cookie.txt")

        root.title("我去图书馆 · 抢座")
        root.geometry("760x600")
        root.minsize(640, 480)

        log.setLevel(logging.INFO)
        log.addHandler(QueueLogHandler(self.q))

        self._build_widgets()
        self._load_cfg_to_ui()
        self._cookie_status()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self.root.after(120, self._poll)
        if self.cookie_file.exists():
            self.root.after(400, self._login_and_refresh)

    # ---------------- widgets

    def _build_widgets(self):
        top = ttk.Frame(self.root, padding=10)
        top.pack(fill="x")

        ttk.Label(top, text="场馆").grid(row=0, column=0, sticky="w")
        self.lib_box = ttk.Combobox(top, width=48, state="readonly")
        self.lib_box.grid(row=0, column=1, columnspan=2, sticky="we", padx=4)
        self.lib_box.bind("<<ComboboxSelected>>", lambda e: self._fetch_layout())

        self.btn_refresh = ttk.Button(top, text="刷新场馆", command=self._refresh_libs)
        self.btn_refresh.grid(row=0, column=3, padx=4)
        self.btn_login = ttk.Button(top, text="检查登录", command=self._check_login)
        self.btn_login.grid(row=0, column=4, padx=4)
        self.login_lbl = ttk.Label(top, text="登录：未检查", foreground="#666")
        self.login_lbl.grid(row=0, column=5, sticky="w", padx=4)

        row = ttk.Frame(self.root, padding=(10, 0))
        row.pack(fill="x")
        ttk.Label(row, text="抢座时间").pack(side="left")
        self.time_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.time_var, width=10).pack(side="left", padx=4)
        ttk.Label(row, text="提前(ms)").pack(side="left", padx=(10, 0))
        self.advance_var = tk.StringVar()
        ttk.Entry(row, textvariable=self.advance_var, width=6).pack(side="left", padx=4)

        self.btn_wait = ttk.Button(row, text="开始等待", command=lambda: self._start(False))
        self.btn_wait.pack(side="left", padx=(16, 4))
        self.btn_now = ttk.Button(row, text="立即抢", command=lambda: self._start(True))
        self.btn_now.pack(side="left", padx=4)
        self.btn_stop = ttk.Button(row, text="停止", command=self._stop)
        self.btn_stop.pack(side="left", padx=4)

        mid = ttk.Frame(self.root, padding=10)
        mid.pack(fill="x")
        ttk.Label(mid, text="座位偏好（按顺序，每行一项）：seat:A区-012 / regex:^A区- / any").pack(anchor="w")
        self.pref_text = tk.Text(mid, height=5, wrap="none", font=("Consolas", 10))
        self.pref_text.pack(fill="x", pady=4)

        self.countdown_lbl = ttk.Label(self.root, text="倒计时：--",
                                       font=("Consolas", 20), foreground="#0a6")
        self.countdown_lbl.pack(anchor="w", padx=12)

        self.log_text = ScrolledText(self.root, height=18, state="disabled",
                                     font=("Consolas", 9))
        self.log_text.pack(fill="both", expand=True, padx=10, pady=(4, 10))

    def _load_cfg_to_ui(self):
        cfg = self.cfg
        self.time_var.set(cfg.get("trigger_time", "06:30:00"))
        self.advance_var.set(str(cfg.get("advance_ms", 120)))
        self.pref_text.insert("1.0", prefs_to_text(cfg.get("seat_preferences")))
        # 场馆稍后由网络结果填充

    # ---------------- misc UI

    def _append_log(self, text):
        self.log_text.configure(state="normal")
        self.log_text.insert("end", text + "\n")
        self.log_text.see("end")
        self.log_text.configure(state="disabled")

    def _cookie_status(self):
        if self.cookie_file.exists():
            log.info("Cookie 文件：%s", self.cookie_file.name)
        else:
            log.warning("缺少 %s，先抓包写入", self.cookie_file.name)

    def _set_busy(self, busy):
        self.busy = busy
        state = "disabled" if busy else "normal"
        for b in (self.btn_refresh, self.btn_login, self.btn_wait, self.btn_now):
            b.configure(state=state)

    def _on_close(self):
        self.stop.set()
        self.root.destroy()

    def _poll(self):
        try:
            while True:
                kind, val = self.q.get_nowait()
                if kind == "log":
                    self._append_log(val)
                elif kind == "status":
                    self.login_lbl.configure(text=val)
                elif kind == "countdown":
                    self.countdown_lbl.configure(text="倒计时：" + fmt_secs(val))
                elif kind == "libs":
                    self._fill_libs(val)
                elif kind == "error":
                    self._append_log("[错误] " + val)
                    messagebox.showerror("出错了", val)
                elif kind == "success":
                    messagebox.showinfo("完成", val)
                elif kind == "idle":
                    self._set_busy(False)
        except queue.Empty:
            pass
        self.root.after(120, self._poll)

    def _client(self):
        if not self.cookie_file.exists():
            raise RuntimeError(f"缺少 {self.cookie_file.name}，请先抓包写入")
        return bot.Client(self.cookie_file.read_text(encoding="utf-8"))

    def _current_lib(self):
        idx = self.lib_box.current()
        if idx < 0 or idx >= len(getattr(self, "libs", [])):
            return None
        return self.libs[idx]

    # ---------------- background runner

    def _run_bg(self, fn, *args):
        if self.busy:
            return
        self._set_busy(True)

        def runner():
            try:
                fn(*args)
            except InterruptedError:
                log.info("已停止")
            except Exception as e:  # noqa: BLE001
                log.exception("后台任务失败")
                self.q.put(("error", str(e)))
            finally:
                self.q.put(("idle",))

        threading.Thread(target=runner, daemon=True).start()

    # ---------------- actions

    def _check_login(self):
        def work():
            c = self._client()
            me = c.me()
            if bot.err_code(me):
                self.q.put(("status", f"登录：失效（{bot.err_msg(me)}）"))
                log.warning("Cookie 失效：%s", bot.err_msg(me))
                return
            cu = ((me.get("data") or {}).get("userAuth") or {}).get("currentUser") or {}
            self.q.put(("status", f"登录：{cu.get('user_student_name') or '已登录'}"))
            log.info("登录有效：%s / %s", cu.get("user_student_name"), cu.get("user_student_no"))
        self._run_bg(work)

    def _refresh_libs(self):
        def work():
            c = self._client()
            libs, raw = c.libs()
            if not libs:
                self.q.put(("error", "场馆列表为空：" + json.dumps(raw, ensure_ascii=False)[:200]))
                return
            self.q.put(("libs", libs))
            log.info("场馆 %d 个", len(libs))
        self._run_bg(work)

    def _fill_libs(self, libs):
        self.libs = libs
        values = [f"{x['lib_id']}  {x.get('lib_name')}" for x in libs]
        self.lib_box.configure(values=values)
        want = int(self.cfg.get("lib_id") or 0)
        idx = next((i for i, x in enumerate(libs) if x["lib_id"] == want), 0)
        self.lib_box.current(idx)
        # 等当前后台任务的 idle 处理完再拉座位图
        self.root.after(300, self._fetch_layout)

    def _login_and_refresh(self):
        # 先登录检查，再刷新场馆；串行执行避免并发
        def work():
            try:
                c = self._client()
                me = c.me()
                if bot.err_code(me):
                    self.q.put(("status", f"登录：失效（{bot.err_msg(me)}）"))
                    return
                cu = ((me.get("data") or {}).get("userAuth") or {}).get("currentUser") or {}
                self.q.put(("status", f"登录：{cu.get('user_student_name') or '已登录'}"))
                libs, raw = c.libs()
                if libs:
                    self.q.put(("libs", libs))
            except Exception as e:  # noqa: BLE001
                self.q.put(("error", str(e)))
        self._run_bg(work)

    def _fetch_layout(self):
        lib = self._current_lib()
        if not lib:
            return
        prefs = parse_prefs(self.pref_text.get("1.0", "end"))
        if not prefs:
            log.warning("座位偏好为空，抢座时会没有候选")
            return

        def work():
            c = self._client()
            lay, raw = c.layout(int(lib["lib_id"]), int(lib.get("lib_type") or 0))
            if lay is None:
                log.warning("座位图获取失败：%s", json.dumps(raw, ensure_ascii=False)[:200])
                return
            cands = bot.build_candidates(lay.get("seats") or [], prefs)
            log.info("座位图 %s 个，偏好命中 %d 个；首个候选：%s",
                     lay.get("seats_total"), len(cands),
                     cands[0].get("name") if cands else "-")
        self._run_bg(work)

    def _stop(self):
        self.stop.set()
        self.countdown_lbl.configure(text="倒计时：已停止")
        log.info("请求停止…")

    def _start(self, now):
        lib = self._current_lib()
        if not lib:
            messagebox.showwarning("提示", "先刷新场馆并选择一个场馆")
            return
        prefs = parse_prefs(self.pref_text.get("1.0", "end"))
        if not prefs:
            messagebox.showwarning("提示", "座位偏好不能为空，至少写一个 any")
            return
        try:
            when = bot.parse_time(self.time_var.get())
        except ValueError:
            messagebox.showwarning("提示", "时间格式应为 HH:MM:SS，例如 06:30:00")
            return
        if not now:
            target = datetime.combine(datetime.now().date(), when)
            if datetime.now() >= target:
                messagebox.showwarning("提示", "今天这个时间已经过了；可改时间或点「立即抢」")
                return

        # 保存界面配置
        self.cfg["lib_id"] = int(lib["lib_id"])
        self.cfg["lib_type"] = int(lib.get("lib_type") or 0)
        self.cfg["trigger_time"] = when.strftime("%H:%M:%S")
        try:
            self.cfg["advance_ms"] = int(self.advance_var.get().strip() or 120)
        except ValueError:
            self.cfg["advance_ms"] = 120
        self.cfg["seat_preferences"] = prefs
        save_cfg(self.cfg)

        self.stop.clear()
        self._run_bg(self._worker_grab, when, now)

    # ---------------- grab worker

    def _wait_ticks(self, target_local):
        while True:
            if self.stop.is_set():
                raise InterruptedError
            rem = target_local - time.time()
            if rem <= 0:
                self.q.put(("countdown", 0.0))
                return
            self.q.put(("countdown", rem))
            time.sleep(min(0.2, max(0.01, rem)))

    def _worker_grab(self, when, now):
        c = self._client()
        me = c.me()
        if bot.err_code(me):
            msg = f"Cookie 失效（{bot.err_msg(me)}），请重新抓包"
            self.q.put(("status", "登录：失效"))
            bot.notify(self.cfg, "Cookie 已过期", msg)
            raise RuntimeError(msg)
        cu = ((me.get("data") or {}).get("userAuth") or {}).get("currentUser") or {}
        self.q.put(("status", f"登录：{cu.get('user_student_name') or '已登录'}"))

        c.sync_clock()
        bot.keep_awake()
        lib_id = int(self.cfg["lib_id"])
        lib_type = int(self.cfg.get("lib_type") or 0)
        target = datetime.combine(datetime.now().date(), when)
        target_local = target.timestamp() - c.offset

        if not now:
            prefetch = int(self.cfg.get("prefetch_seconds", 90))
            wait_to = target_local - prefetch
            if wait_to > time.time():
                log.info("等待至 %s（提前 %ds 拉座位图）", when, prefetch)
                self._wait_ticks(wait_to)

        lay, raw = c.layout(lib_id, lib_type)
        if lay is None:
            raise RuntimeError("座位图获取失败：" + json.dumps(raw, ensure_ascii=False)[:200])
        cands = bot.build_candidates(lay.get("seats") or [], self.cfg.get("seat_preferences"))
        log.info("座位图 %s 个，偏好命中 %d 个", lay.get("seats_total"), len(cands))
        if not cands:
            raise RuntimeError("没有候选座位，检查座位偏好")

        if not now:
            self._wait_ticks(target_local - int(self.cfg.get("advance_ms", 120)) / 1000.0)

        rc = bot.do_grab(self.cfg, c, cands, "立即" if now else f"定时 {when}", stop=self.stop)
        self.q.put(("countdown", None))
        if rc == 0:
            self.q.put(("success", "抢座成功，详情见日志和微信推送"))
        elif rc == 4:
            log.info("已停止")
        elif rc == 2:
            self.q.put(("status", "登录：失效"))


def main():
    root = tk.Tk()
    try:
        ttk.Style().theme_use("vista")
    except Exception:
        pass
    App(root)
    root.mainloop()


if __name__ == "__main__":
    main()
