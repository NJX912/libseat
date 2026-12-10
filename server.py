#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""LibSeat 本地 Web 应用：API + 静态页面 + 抢座工作线程。

双击 exe / 运行本文件后，浏览器自动打开 http://127.0.0.1:8765/
"""
import json
import logging
import os
import sys
import threading
import time
import webbrowser
from collections import Counter, deque
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

# 兼容 `py -I server.py`：隔离模式不会自动把脚本目录加入 sys.path
sys.path.insert(0, str(Path(__file__).resolve().parent))

import bot  # noqa: E402

# ---------------------------------------------------------------- 路径

FROZEN = bool(getattr(sys, "frozen", False))
BASE = Path(sys.executable).resolve().parent if FROZEN else Path(__file__).resolve().parent
WEB = Path(getattr(sys, "_MEIPASS", BASE)) / "web"

DEFAULT_CONFIG = {
    "lib_id": 0,
    "lib_type": 0,
    "trigger_time": "07:00:00",
    "advance_ms": 120,
    "prefetch_seconds": 90,
    "max_attempts": 8,
    "seat_preferences": [{"mode": "any"}],
    "pushplus_token": "",
    "wecom_webhook": "",
    "cookie_file": "cookie.txt",
}

CONFIG_FILE = BASE / "config.json"
HISTORY_FILE = BASE / "history.json"

log = logging.getLogger("libseat")

PORT = int(os.environ.get("LIBSEAT_PORT", "8765"))


def ensure_config():
    if not CONFIG_FILE.exists():
        CONFIG_FILE.write_text(json.dumps(DEFAULT_CONFIG, ensure_ascii=False, indent=2),
                               encoding="utf-8")
    try:
        cfg = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except Exception:
        cfg = dict(DEFAULT_CONFIG)
    for k, v in DEFAULT_CONFIG.items():
        cfg.setdefault(k, v)
    cfg.pop("lan_token", None)
    return cfg


def save_config(cfg):
    CONFIG_FILE.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8")


def jwt_expire_at(cookie_text):
    """从 Cookie 里的 Authorization JWT 读出 expireAt（秒级时间戳），读不到返回 None。"""
    import base64
    import re
    m = re.search(r"Authorization=([A-Za-z0-9_.\-]+)", cookie_text or "")
    if not m:
        return None
    parts = m.group(1).split(".")
    if len(parts) < 2:
        return None
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        data = json.loads(base64.urlsafe_b64decode(payload))
        return int(data.get("expireAt") or 0) or None
    except Exception:
        return None


# ---------------------------------------------------------------- 状态

class State:
    def __init__(self):
        self.lock = threading.RLock()
        self.config = ensure_config()
        self.cookie_file = BASE / self.config.get("cookie_file", "cookie.txt")
        self.logs = deque(maxlen=800)
        self.seq = 0
        self.phase = "idle"
        self.last_phase = "idle"
        self.busy = False
        self.countdown_end = None
        self.countdown_start = None
        self._cookie_exp_cache = (None, None)  # (mtime, expireAt)
        self.offset = 0.0
        self.login = {"ok": None, "name": "", "msg": "未检查"}
        self.libs = []
        self.result = None
        self.stop = threading.Event()
        self.history = self._load_history()

    def _load_history(self):
        try:
            data = json.loads(HISTORY_FILE.read_text(encoding="utf-8"))
            return data if isinstance(data, list) else []
        except Exception:
            return []

    def save_history(self):
        try:
            HISTORY_FILE.write_text(json.dumps(self.history[:20], ensure_ascii=False, indent=2),
                                    encoding="utf-8")
        except Exception:
            log.exception("保存历史失败")

    def add_log(self, msg, level="info"):
        with self.lock:
            self.seq += 1
            self.logs.append({
                "seq": self.seq,
                "t": datetime.now().strftime("%H:%M:%S"),
                "level": level,
                "msg": msg,
            })

    def set_phase(self, phase):
        with self.lock:
            self.phase = phase
            if phase != "error":
                self.last_phase = phase

    def set_login(self, ok, name="", msg=""):
        with self.lock:
            self.login = {"ok": ok, "name": name, "msg": msg}

    def snapshot(self, since=0):
        with self.lock:
            cookie_ok = self.cookie_file.exists()
            cookie_exp = None
            if cookie_ok:
                try:
                    mtime = self.cookie_file.stat().st_mtime
                    if self._cookie_exp_cache[0] != mtime:
                        exp = jwt_expire_at(self.cookie_file.read_text(encoding="utf-8"))
                        self._cookie_exp_cache = (mtime, exp)
                    cookie_exp = self._cookie_exp_cache[1]
                except Exception:
                    cookie_exp = None
            return {
                "seq": self.seq,
                "phase": self.phase,
                "last_phase": self.last_phase,
                "busy": self.busy,
                "countdown_end": self.countdown_end,
                "countdown_start": self.countdown_start,
                "offset": self.offset,
                "login": dict(self.login),
                "libs": self.libs,
                "result": self.result,
                "history": self.history[:10],
                "has_cookie": cookie_ok,
                "cookie_mtime": (datetime.fromtimestamp(self.cookie_file.stat().st_mtime)
                                 .strftime("%m-%d %H:%M") if cookie_ok else None),
                "cookie_exp": cookie_exp,
                "logs": [x for x in self.logs if x["seq"] > since],
            }


state = State()


class LogBridge(logging.Handler):
    def emit(self, record):
        try:
            state.add_log(record.getMessage(), record.levelname.lower())
        except Exception:
            pass


# ---------------------------------------------------------------- 工作线程

def wait_tick(target_local):
    bot.wait_until(target_local, state.stop)


def run_worker(opts):
    st = state
    try:
        bot.keep_awake()  # 等待/抢座期间阻止空闲休眠（线程结束时自动解除）
        st.set_phase("checking")
        st.add_log("开始检查登录态")
        if not st.cookie_file.exists():
            raise RuntimeError(f"缺少 {st.cookie_file.name}：请先抓包并把 Cookie 写入该文件")

        c = bot.Client(st.cookie_file.read_text(encoding="utf-8"))
        me = c.me()
        if bot.err_code(me):
            msg = f"Cookie 失效：{bot.err_msg(me)}"
            st.set_login(False, msg=msg)
            bot.notify(st.config, "Cookie 已过期", msg)
            raise RuntimeError(msg)
        cu = ((me.get("data") or {}).get("userAuth") or {}).get("currentUser") or {}
        name = cu.get("user_student_name") or "已登录"
        st.set_login(True, name=name, msg="已登录")
        st.add_log(f"登录有效：{name}")

        c.sync_clock()
        with st.lock:
            st.offset = c.offset
        st.add_log(f"对时完成，偏差 {c.offset:+.3f}s")

        lib_id = int(opts.get("lib_id") or st.config.get("lib_id") or 0)
        lib_type = int(opts.get("lib_type") or st.config.get("lib_type") or 0)
        if not lib_id:
            raise RuntimeError("没有选择场馆")

        now_mode = bool(opts.get("now"))
        time_str = opts.get("time") or st.config.get("trigger_time", "07:00:00")
        target = datetime.combine(datetime.now().date(), bot.parse_time(time_str))
        target_local = target.timestamp() - c.offset
        prefetch = int(opts.get("prefetch_seconds") or st.config.get("prefetch_seconds", 90))
        advance = int(opts.get("advance_ms") or st.config.get("advance_ms", 120))

        if not now_mode:
            if target_local <= time.time():
                raise RuntimeError("该时间今天已经过了，请改用「立即抢」")
            with st.lock:
                st.set_phase("waiting")
                st.countdown_end = target_local
                st.countdown_start = time.time()
            st.add_log(f"等待至 {target.strftime('%H:%M:%S')}（提前 {prefetch}s 拉座位图）")
            wait_tick(target_local - prefetch)

        st.set_phase("prefetch")
        st.add_log("获取座位图…")
        lay, raw = c.layout(lib_id, lib_type)
        if lay is None:
            raise RuntimeError("座位图获取失败：" + json.dumps(raw, ensure_ascii=False)[:200])
        prefs = opts.get("seat_preferences") or st.config.get("seat_preferences") or []
        cands = bot.build_candidates(lay.get("seats") or [], prefs)
        st.add_log(f"座位图 {lay.get('seats_total')} 个，偏好命中 {len(cands)} 个")
        if not cands:
            raise RuntimeError("没有匹配的候选座位，请检查座位偏好")

        if not now_mode:
            wait_tick(target_local - advance / 1000.0)

        st.set_phase("grabbing")
        cfg = dict(st.config)
        cfg.update({
            "lib_id": lib_id,
            "lib_type": lib_type,
            "advance_ms": advance,
            "max_attempts": int(opts.get("max_attempts") or st.config.get("max_attempts", 8)),
        })

        def on_result(res):
            with st.lock:
                st.result = res
                st.history.insert(0, {
                    "time": datetime.now().strftime("%m-%d %H:%M:%S"),
                    "ok": res.get("ok"),
                    "seat": res.get("seat") or "",
                    "message": res.get("message") or "",
                })
                del st.history[20:]
            st.save_history()

        rc = bot.do_grab(cfg, c, cands, "立即" if now_mode else f"定时 {time_str}",
                         stop=st.stop, on_result=on_result)
        if rc == 0:
            st.set_phase("done")
        elif rc == 4:
            st.set_phase("idle")
        else:
            st.set_phase("error")
    except InterruptedError:
        st.add_log("已手动停止")
        with st.lock:
            st.set_phase("idle")
            st.result = {"ok": False, "reason": "stopped", "message": "已停止",
                         "at": datetime.now().strftime("%H:%M:%S")}
    except Exception as e:  # noqa: BLE001
        st.add_log(str(e), "error")
        with st.lock:
            st.set_phase("error")
            if not st.result:
                st.result = {"ok": False, "reason": "error", "message": str(e),
                             "at": datetime.now().strftime("%H:%M:%S")}
    finally:
        with st.lock:
            st.busy = False
            st.countdown_end = None
            st.countdown_start = None


# ---------------------------------------------------------------- API

def require_cookie():
    if not state.cookie_file.exists():
        raise RuntimeError(f"缺少 {state.cookie_file.name}，请先抓包写入")


def api_check(_body):
    require_cookie()
    c = bot.Client(state.cookie_file.read_text(encoding="utf-8"))
    me = c.me()
    if bot.err_code(me):
        msg = bot.err_msg(me)
        state.set_login(False, msg=msg)
        state.add_log(f"登录检查失败：{msg}", "warning")
        return {"ok": True, "login": {"ok": False, "msg": msg}}
    cu = ((me.get("data") or {}).get("userAuth") or {}).get("currentUser") or {}
    name = cu.get("user_student_name") or "已登录"
    state.set_login(True, name=name, msg="已登录")
    state.add_log(f"登录有效：{name}（{cu.get('user_student_no') or ''}）")
    return {"ok": True, "login": {"ok": True, "name": name,
                                  "student_no": cu.get("user_student_no") or "",
                                  "school": cu.get("user_sch") or ""}}


def api_libs(_body):
    require_cookie()
    c = bot.Client(state.cookie_file.read_text(encoding="utf-8"))
    libs, raw = c.libs()
    if not libs:
        raise RuntimeError("场馆列表为空：" + json.dumps(raw, ensure_ascii=False)[:200])
    data = []
    for x in libs:
        rt = x.get("lib_rt") or {}
        data.append({
            "lib_id": x.get("lib_id"),
            "lib_name": x.get("lib_name"),
            "lib_floor": x.get("lib_floor"),
            "lib_type": x.get("lib_type"),
            "is_open": x.get("is_open"),
            "seats_has": rt.get("seats_has"),
            "seats_total": rt.get("seats_total"),
            "open_time_str": rt.get("open_time_str"),
            "close_time_str": rt.get("close_time_str"),
            "advance_booking": rt.get("advance_booking"),
        })
    with state.lock:
        state.libs = data
    state.add_log(f"场馆列表已刷新，共 {len(data)} 个")
    return {"ok": True, "libs": data}


def api_layout(body):
    require_cookie()
    lib_id = int(body.get("lib_id") or 0)
    lib_type = int(body.get("lib_type") or 0)
    c = bot.Client(state.cookie_file.read_text(encoding="utf-8"))
    lay, raw = c.layout(lib_id, lib_type)
    if lay is None:
        raise RuntimeError("座位图获取失败：" + json.dumps(raw, ensure_ascii=False)[:200])
    seats = lay.get("seats") or []
    prefs = body.get("seat_preferences") or []
    cands = bot.build_candidates(seats, prefs)
    counts = Counter(str(s.get("status")) for s in seats)
    return {
        "ok": True,
        "total": lay.get("seats_total") or len(seats),
        "candidates": len(cands),
        "sample": [s.get("name") for s in cands[:12]],
        "status_counts": dict(counts),
    }


# ---------------------------------------------------------------- 座位图

# 2026-12-10 实测（126500 与列表 seats_has 对上）：
#   seat_status 1=可选(白) 2=暂离(灰) 3=有人(红)；0 只出现在非座位元素上
SEAT_STATES = {1: "free", 2: "away", 3: "occupied", 4: "supervise"}
# 非座位元素按 type 画成官方页面里的浅蓝小条
FURN = {2: "desk", 7: "entrance"}


def normalize_seat(s):
    """把官方座位字段统一成前端认识的状态。"""
    name = (s.get("name") or "").strip()
    try:
        raw = int(s.get("seat_status"))
    except (TypeError, ValueError):
        raw = None
    try:
        seat_type = int(s.get("type") or 0)
    except (TypeError, ValueError):
        seat_type = 0
    if seat_type == 1 and name:
        return {
            "key": s.get("key"),
            "name": name,
            "x": s.get("x"),
            "y": s.get("y"),
            "type": seat_type,
            "raw": raw,
            "seat": True,
            "state": SEAT_STATES.get(raw, "occupied"),
        }
    return {
        "key": s.get("key"),
        "name": name,
        "x": s.get("x"),
        "y": s.get("y"),
        "type": seat_type,
        "seat": False,
        "state": FURN.get(seat_type, "bar"),
    }


def api_seatmap(body):
    """电脑端座位图：真实座位 + 状态，前端点选后写入「指定座位」偏好。"""
    require_cookie()
    lib_id = int(body.get("lib_id") or 0)
    if not lib_id:
        raise RuntimeError("请先选择场馆")
    lib_type = int(body.get("lib_type") or 0)
    c = bot.Client(state.cookie_file.read_text(encoding="utf-8"))
    lay, raw = c.layout(lib_id, lib_type)
    if lay is None:
        raise RuntimeError("座位图获取失败：" + json.dumps(raw, ensure_ascii=False)[:200])
    seats = [normalize_seat(s) for s in lay.get("seats") or []]
    seats = [s for s in seats if s["x"] is not None and s["y"] is not None]
    counts = Counter(s["state"] for s in seats if s["seat"])
    xs = [float(s["x"]) for s in seats]
    ys = [float(s["y"]) for s in seats]
    return {
        "ok": True,
        "lib_id": lib_id,
        "max_x": max(xs) if xs else 0,
        "max_y": max(ys) if ys else 0,
        "total": lay.get("seats_total") or sum(counts.values()),
        "seats_left": counts.get("free", 0),
        "status_counts": dict(counts),
        "seats": seats,
        "fetched_at": time.time(),
    }


def api_start(body):
    if state.busy:
        raise RuntimeError("已有任务在运行，请先停止")
    lib_id = int(body.get("lib_id") or 0)
    if not lib_id:
        raise RuntimeError("请先选择场馆")
    prefs = body.get("seat_preferences") or []
    if not prefs:
        raise RuntimeError("请至少添加一个座位偏好")
    if not body.get("now"):
        hhmmss = body.get("time") or state.config.get("trigger_time", "07:00:00")
        target = datetime.combine(datetime.now().date(), bot.parse_time(hhmmss))
        try:
            exp = jwt_expire_at(state.cookie_file.read_text(encoding="utf-8"))
        except Exception:
            exp = None
        if exp and exp < target.timestamp():
            raise RuntimeError(
                f"Cookie 有效期至 {datetime.fromtimestamp(exp):%H:%M}，早于抢座时间 "
                f"{target:%H:%M}；请先在微信里重新抓一次 Cookie")
    opts = {
        "lib_id": lib_id,
        "lib_type": int(body.get("lib_type") or 0),
        "time": body.get("time") or state.config.get("trigger_time", "07:00:00"),
        "now": bool(body.get("now")),
        "advance_ms": int(body.get("advance_ms") or state.config.get("advance_ms", 120)),
        "max_attempts": int(body.get("max_attempts") or state.config.get("max_attempts", 8)),
        "prefetch_seconds": int(body.get("prefetch_seconds") or state.config.get("prefetch_seconds", 90)),
        "seat_preferences": prefs,
    }
    with state.lock:
        state.config.update({k: opts[k] for k in
                             ("lib_id", "lib_type", "advance_ms",
                              "max_attempts", "prefetch_seconds", "seat_preferences")})
        state.config["trigger_time"] = opts["time"]
        state.busy = True
        state.stop.clear()
        state.result = None
        state.set_phase("checking")
        state.countdown_end = None
        state.countdown_start = None
        save_config(state.config)
    state.add_log("任务已启动")
    threading.Thread(target=run_worker, args=(opts,), daemon=True).start()
    return {"ok": True}


def api_stop(_body):
    state.stop.set()
    state.add_log("收到停止请求")
    return {"ok": True}


def api_push_test(_body):
    if not (state.config.get("pushplus_token") or "").strip() and \
            not (state.config.get("wecom_webhook") or "").strip():
        raise RuntimeError("还没有配置推送通道，请先填写 Token 或 Webhook")
    bot.notify(state.config, "LibSeat 测试推送", "如果你看到这条消息，推送通道正常。")
    return {"ok": True}


def api_config(_body):
    return {"ok": True, "config": state.config}


def api_config_save(body):
    allowed = {"pushplus_token", "wecom_webhook", "cookie_file", "seat_preferences",
               "trigger_time", "advance_ms", "prefetch_seconds", "max_attempts",
               "lib_id", "lib_type"}
    with state.lock:
        for k in allowed & set(body):
            state.config[k] = body[k]
        save_config(state.config)
        state.cookie_file = BASE / state.config.get("cookie_file", "cookie.txt")
    return {"ok": True, "config": state.config}


def api_history(_body):
    return {"ok": True, "history": state.history[:10]}


def api_quit(_body):
    state.stop.set()
    state.add_log("程序退出")

    def _exit_soon():
        time.sleep(0.25)  # 留出时间把响应发回页面
        os._exit(0)

    threading.Thread(target=_exit_soon, daemon=True).start()
    return {"ok": True}


ROUTES = {
    ("GET", "/api/state"): lambda b: None,  # 特判
    ("GET", "/api/config"): api_config,
    ("GET", "/api/history"): api_history,
    ("POST", "/api/check"): api_check,
    ("POST", "/api/libs"): api_libs,
    ("POST", "/api/layout"): api_layout,
    ("POST", "/api/start"): api_start,
    ("POST", "/api/stop"): api_stop,
    ("POST", "/api/push/test"): api_push_test,
    ("POST", "/api/config"): api_config_save,
    ("POST", "/api/quit"): api_quit,
    ("POST", "/api/seatmap"): api_seatmap,
}


# ---------------------------------------------------------------- HTTP

MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".ico": "image/x-icon",
    ".woff2": "font/woff2",
}


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "LibSeat/1.0"

    def log_message(self, fmt, *args):
        pass

    def _send(self, code, payload, ctype="application/json; charset=utf-8", headers=None):
        if isinstance(payload, (dict, list)):
            payload = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        elif isinstance(payload, str):
            payload = payload.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.send_header("Cache-Control", "no-store")
        for k, v in headers or []:
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(payload)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _body(self):
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        raw = self.rfile.read(n)
        try:
            return json.loads(raw.decode("utf-8"))
        except Exception:
            return {}

    def do_GET(self):
        parsed = urlparse(self.path)
        if parsed.path == "/api/state":
            qs = parse_qs(parsed.query)
            since = int((qs.get("since") or ["0"])[0] or 0)
            return self._send(200, state.snapshot(since))
        if parsed.path.startswith("/api/"):
            fn = ROUTES.get(("GET", parsed.path))
            if not fn:
                return self._send(404, {"ok": False, "error": "not found"})
            return self._safe(fn, {})
        self._static(parsed.path)

    def do_POST(self):
        parsed = urlparse(self.path)
        fn = ROUTES.get(("POST", parsed.path))
        if not fn:
            return self._send(404, {"ok": False, "error": "not found"})
        self._safe(fn, self._body())

    def _safe(self, fn, body):
        try:
            res = fn(body)
            if res is None:
                res = {"ok": True}
            self._send(200, res)
        except Exception as e:  # noqa: BLE001
            log.warning("API 失败：%s", e)
            self._send(400, {"ok": False, "error": str(e)})

    def _static(self, path):
        if path in ("/", ""):
            rel = "index.html"
        elif path == "/favicon.ico":
            rel = "favicon.ico"
        elif path.startswith("/static/"):
            rel = path[len("/static/"):]
        else:
            return self._send(404, "not found", "text/plain; charset=utf-8")
        p = (WEB / rel).resolve()
        try:
            p.relative_to(WEB.resolve())
        except ValueError:
            return self._send(403, "forbidden", "text/plain; charset=utf-8")
        if not p.is_file():
            if rel == "favicon.ico":
                return self._send(204, b"", "image/x-icon")
            return self._send(404, "not found", "text/plain; charset=utf-8")
        ctype = MIME.get(p.suffix.lower(), "application/octet-stream")
        self._send(200, p.read_bytes(), ctype)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- main

def fatal(msg):
    try:
        (BASE / "startup-error.log").write_text(
            f"{datetime.now()} {msg}\n", encoding="utf-8")
    except Exception:
        pass
    if FROZEN and os.name == "nt":
        try:
            import ctypes
            ctypes.windll.user32.MessageBoxW(0, msg, "LibSeat 启动失败", 0x10)
        except Exception:
            pass


def existing_instance():
    """已有一个 LibSeat 在跑时返回其端口，避免开出第二份状态。"""
    if os.environ.get("LIBSEAT_PORT"):
        return None
    import urllib.request
    for p in range(8765, 8785):
        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{p}/api/state", timeout=0.35) as r:
                if not r.headers.get("Server", "").startswith("LibSeat"):
                    continue
                data = json.loads(r.read().decode("utf-8"))
                if "seq" in data and "phase" in data:
                    return p
        except Exception:
            continue
    return None


def main():
    # --noconsole 打包后 sys.stderr 为 None，避免 logging/print 崩溃
    has_console = sys.stderr is not None
    if has_console:
        logging.basicConfig(level=logging.INFO)
    log.setLevel(logging.INFO)
    log.addHandler(LogBridge())
    log.propagate = has_console
    try:
        (BASE / "logs").mkdir(exist_ok=True)
        fh = logging.FileHandler(
            BASE / "logs" / f"libseat-{datetime.now():%Y%m%d}.log", encoding="utf-8")
        fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
        log.addHandler(fh)
    except Exception:
        pass

    old = existing_instance()
    if old:
        url = f"http://127.0.0.1:{old}/"
        if not os.environ.get("LIBSEAT_NO_BROWSER"):
            webbrowser.open(url)
        return 0

    global PORT
    port = int(os.environ.get("LIBSEAT_PORT", "8765"))
    httpd = None
    for p in range(port, port + 20):
        try:
            httpd = Server(("127.0.0.1", p), Handler)
            port = p
            break
        except OSError:
            continue
    PORT = port
    if httpd is None:
        fatal("端口 8765-8784 都被占用了")
        return 1

    url = f"http://127.0.0.1:{port}/"
    if has_console:
        print(f"LibSeat 已启动：{url}")
        print(f"数据目录：{BASE}")
        print("关闭本窗口即退出程序。")

    if not os.environ.get("LIBSEAT_NO_BROWSER"):
        threading.Timer(0.6, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception as exc:  # noqa: BLE001
        import traceback
        fatal(f"{exc}\n\n{traceback.format_exc()}")
        raise
