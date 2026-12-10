#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""我去图书馆(traceint) 单机自动抢座 — 当天场次。

用法:
    py -I bot.py --check      只读：校验 Cookie、列场馆、打印偏好命中
    py -I bot.py --now        立即按偏好顺序预约一次（测试/补抢）
    py -I bot.py              等到 config.trigger_time 自动抢

依赖: requests（py -m pip install requests）
"""
import argparse
import json
import logging
import random
import sys
import time
from datetime import datetime, time as dtime
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

try:
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

HERE = Path(__file__).resolve().parent
API = "https://wechat.v2.traceint.com/index.php/graphql/"
SITE = "https://wechat.v2.traceint.com/"
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/144.0.0.0 Safari/537.36 NetType/WIFI "
    "MicroMessenger/7.0.20.1781(0x6700143B) WindowsWechat(0x63090a13) "
    "UnifiedPCWindowsWechat(0xf2542035) XWEB/26134 Flue"
)

Q_ME = """query getCurrentUser {
  userAuth { currentUser {
    user_id user_nick user_student_no user_student_name
    user_sch user_deny { deny_deadline deny_reason }
  } }
}"""

Q_LIBS = """query list {
  userAuth { reserve { libs(libType: -1) {
    lib_id lib_name lib_floor lib_type is_open
    lib_rt { seats_total seats_has open_time_str close_time_str advance_booking }
  } } }
}"""

Q_LAYOUT = """query libLayout($libId: Int, $libType: Int) {
  userAuth { reserve { libs(libType: $libType, libId: $libId) {
    lib_layout {
      seats_total seats_booking seats_used
      seats { x y key type name seat_status status }
    }
  } } }
}"""

Q_RESERVE = """mutation reserueSeat($libId: Int!, $seatKey: String!, $captchaCode: String, $captcha: String!) {
  userAuth { reserve { reserueSeat(
    libId: $libId, seatKey: $seatKey, captchaCode: $captchaCode, captcha: $captcha
  ) } }
}"""

Q_MY_RESERVE = """query reserve {
  userAuth { reserve { reserve { status token seat_name lib_name } getSToken } }
}"""

log = logging.getLogger("libseat")


# ---------------------------------------------------------------- infra

def setup_logging():
    log.setLevel(logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s")
    sh = logging.StreamHandler(sys.stdout)
    sh.setFormatter(fmt)
    log.addHandler(sh)
    (HERE / "logs").mkdir(exist_ok=True)
    fh = logging.FileHandler(HERE / "logs" / f"bot-{datetime.now():%Y%m%d}.log", encoding="utf-8")
    fh.setFormatter(fmt)
    log.addHandler(fh)


def load_config():
    path = HERE / "config.json"
    if not path.exists():
        sys.exit(f"[!] 缺少 {path.name}，先复制 config.example.json")
    return json.loads(path.read_text(encoding="utf-8"))


def keep_awake():
    """等待期间阻止系统空闲休眠。"""
    try:
        import ctypes
        ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
        ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
    except Exception:
        pass


class Client:
    def __init__(self, cookie_raw):
        self.s = requests.Session()
        self.s.headers.update({
            "User-Agent": UA,
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Origin": "https://web.traceint.com",
            "Referer": "https://web.traceint.com/",
            "App-Version": "2.2.9",
        })
        raw = cookie_raw.strip()
        if raw.lower().startswith("cookie:"):
            raw = raw.split(":", 1)[1].strip()
        # 抓包工具常把多条 Cookie 用逗号拼起来，统一成分号
        raw = raw.replace("\n", ";").replace(",", ";")
        for part in raw.split(";"):
            part = part.strip()
            if "=" in part:
                k, v = part.split("=", 1)
                self.s.cookies.set(k.strip(), v.strip())
        self.offset = 0.0  # server_epoch - local_epoch

    def gql(self, name, query, variables=None):
        r = self.s.post(API, json={"operationName": name, "query": query,
                                   "variables": variables or {}}, timeout=20)
        try:
            return r.json()
        except ValueError:
            return {"errors": [{"code": r.status_code, "msg": r.text[:200]}]}

    def sync_clock(self):
        try:
            r = self.s.head(SITE, timeout=10, allow_redirects=False)
            d = r.headers.get("Date")
            if d:
                self.offset = parsedate_to_datetime(d).timestamp() - time.time()
                log.info("对时完成，本机偏差 %+.3fs", self.offset)
        except Exception as e:
            log.warning("对时失败，按本机时间运行：%s", e)
        return self.offset

    def me(self):
        return self.gql("getCurrentUser", Q_ME)

    def libs(self):
        resp = self.gql("list", Q_LIBS)
        return (((resp.get("data") or {}).get("userAuth") or {})
                .get("reserve", {}) or {}).get("libs", []) or [], resp

    def layout(self, lib_id, lib_type):
        resp = self.gql("libLayout", Q_LAYOUT, {"libId": lib_id, "libType": lib_type})
        try:
            lay = resp["data"]["userAuth"]["reserve"]["libs"][0]["lib_layout"]
        except (KeyError, IndexError, TypeError):
            return None, resp
        fix_seat_names(lay.get("seats") or [])
        return lay, resp

    def reserve(self, lib_id, seat_key):
        return self.gql("reserueSeat", Q_RESERVE, {
            "libId": int(lib_id), "seatKey": seat_key,
            "captchaCode": "", "captcha": "",
        })

    def my_reserve(self):
        return self.gql("reserve", Q_MY_RESERVE)


def fix_seat_names(seats):
    """官方数据里个别座位 name 是 'undefined'（实测 515 自习室 181/183 中间那个）。

    用 1..N 里唯一缺的编号补上（该位置实测左右是 183/181，即第 182 号）；
    补不出来就用 key 兜底——预约只认 key，名字只用于显示和偏好匹配。
    """
    nums = set()
    for s in seats:
        n = (s.get("name") or "").strip()
        if n.isdigit():
            nums.add(int(n))
    for s in seats:
        raw = (s.get("name") or "").strip()
        if int(s.get("type") or 0) != 1:
            continue
        if raw and raw.lower() not in ("undefined", "null", "none"):
            continue
        missing = next((n for n in range(1, (max(nums) if nums else 0) + 2)
                        if n not in nums), None)
        if missing is not None:
            s["name"] = str(missing)
            nums.add(missing)
            log.warning("座位 %s 官方名称为 %r，按唯一缺号补为 %s",
                        s.get("key"), raw, missing)
        else:
            s["name"] = f"座位{s.get('key')}"


def err_code(resp):
    if resp.get("errors"):
        try:
            return int(resp["errors"][0].get("code") or -1)
        except (TypeError, ValueError):
            return -1
    try:
        return int(resp.get("code", 0))
    except (TypeError, ValueError):
        return 0


def err_msg(resp):
    if resp.get("errors"):
        return str((resp["errors"][0] or {}).get("msg"))
    return str(resp.get("msg", ""))


def reserve_ok(resp):
    if resp.get("errors"):
        return False
    v = ((((resp.get("data") or {}).get("userAuth") or {})
          .get("reserve") or {}).get("reserueSeat"))
    return resp.get("code") == 0 if v is None else bool(v)


def notify(cfg, title, content):
    log.info("通知：%s | %s", title, content)
    token = (cfg.get("pushplus_token") or "").strip()
    if token:
        try:
            requests.post("https://www.pushplus.plus/send", json={
                "token": token, "title": title, "content": content, "template": "txt",
            }, timeout=10)
        except Exception as e:
            log.warning("PushPlus 推送失败：%s", e)
    hook = (cfg.get("wecom_webhook") or "").strip()
    if hook:
        try:
            requests.post(hook, json={"msgtype": "text",
                                      "text": {"content": f"{title}\n{content}"}}, timeout=10)
        except Exception as e:
            log.warning("企业微信推送失败：%s", e)


# ---------------------------------------------------------------- seat prefs

def is_seat(s):
    """lib_layout 里除座位外还有桌子和装饰条：type=1 且有名字的才是真座位。"""
    return int(s.get("type") or 0) == 1 and bool((s.get("name") or "").strip())


def build_candidates(seats, prefs):
    """按偏好顺序生成候选座位（去重，保持顺序）。"""
    seats = [s for s in seats if is_seat(s)]
    out, seen = [], set()

    def add(seat):
        k = seat.get("key")
        if k and k not in seen:
            seen.add(k)
            out.append(seat)

    for p in prefs or []:
        mode = (p.get("mode") or "").lower()
        if mode == "names":
            want = list(p.get("values") or [])
            by_name = {}
            for s in seats:
                by_name.setdefault(s.get("name"), s)
            for name in want:
                s = by_name.get(name)
                if s is not None:
                    add(s)
        elif mode == "regex":
            import re
            try:
                pat = re.compile(p.get("pattern") or "$^")
            except re.error as e:
                log.warning("偏好正则无效 %r：%s", p.get("pattern"), e)
                continue
            for s in seats:
                if pat.search(s.get("name") or ""):
                    add(s)
        elif mode == "any":
            for s in seats:
                add(s)
    # 当前就能约的座位优先（放号前全是占用，等价于原顺序）
    out.sort(key=lambda s: 0 if s.get("seat_status") == 1 else 1)
    return out


def parse_time(s):
    """接受 7:00 / 07:00 / 07:00:00。"""
    s = (s or "").strip()
    for fmt in ("%H:%M:%S", "%H:%M"):
        try:
            return datetime.strptime(s, fmt).time()
        except ValueError:
            pass
    raise ValueError(f"时间格式应为 HH:MM[:SS]：{s!r}")


def wait_until(target_local_ts, stop=None):
    """睡到本机时间戳 target_local_ts（已扣掉服务器偏差）。"""
    while True:
        if stop is not None and stop.is_set():
            raise InterruptedError
        rem = target_local_ts - time.time()
        if rem <= 0:
            return
        if rem > 0.2:
            time.sleep(min(rem - 0.15, 0.5))
        else:
            time.sleep(0.001)


# ---------------------------------------------------------------- main

def _report(cb, ok, seat=None, reason="", message=""):
    if cb is None:
        return
    try:
        cb({"ok": ok, "seat": seat, "reason": reason, "message": message,
            "at": datetime.now().strftime("%H:%M:%S")})
    except Exception:
        log.exception("on_result 回调失败")


def do_grab(cfg, c, cands, reason, stop=None, on_result=None):
    lib_id = int(cfg["lib_id"])
    max_n = int(cfg.get("max_attempts", 8))
    log.info("开始预约（%s），候选 %d 个，取前 %d", reason, len(cands), max_n)
    last = None
    for i, seat in enumerate(cands[:max_n], 1):
        if stop is not None and stop.is_set():
            log.info("已手动停止")
            _report(on_result, False, reason="stopped", message="已停止")
            return 4
        t0 = time.time()
        resp = c.reserve(lib_id, seat.get("key"))
        cost = (time.time() - t0) * 1000
        log.info("尝试 %d/%d %s(%s) %.0fms -> %s", i, min(max_n, len(cands)),
                 seat.get("name"), seat.get("key"), cost,
                 json.dumps(resp, ensure_ascii=False)[:400])
        last = resp
        if reserve_ok(resp):
            log.info("预约成功：%s", seat.get("name"))
            time.sleep(0.5)
            verify = c.my_reserve()
            log.info("复核：%s", json.dumps(verify, ensure_ascii=False)[:500])
            notify(cfg, "抢座成功",
                   f"{seat.get('name')} 已预约\n复核: {json.dumps(verify, ensure_ascii=False)[:300]}")
            _report(on_result, True, seat=seat.get("name"), reason="ok",
                    message=f"{seat.get('name')} 已预约")
            return 0
        code = err_code(resp)
        if code == 1000:
            notify(cfg, "抢座需要验证码", f"{seat.get('name')} 触发验证码，请手动处理")
            _report(on_result, False, reason="captcha", message="触发验证码，请手动处理")
            return 3
        if code == 40001:
            notify(cfg, "Cookie 已过期", "请重新抓包更新 cookie.txt")
            _report(on_result, False, reason="cookie", message="Cookie 已过期")
            return 2
        time.sleep(random.uniform(0.08, 0.15))
    notify(cfg, "抢座失败", f"候选全部失败，最后响应：{json.dumps(last, ensure_ascii=False)[:300]}")
    _report(on_result, False, reason="no_seat", message="候选座位全部失败")
    return 1


def cmd_check(cfg, c):
    me = c.me()
    if err_code(me):
        log.error("Cookie 无效：%s (code=%s)", err_msg(me), err_code(me))
        return 2
    cu = ((me.get("data") or {}).get("userAuth") or {}).get("currentUser") or {}
    log.info("登录有效：%s / %s @ %s", cu.get("user_student_name"),
             cu.get("user_student_no"), cu.get("user_sch"))
    if cu.get("user_deny"):
        log.warning("账号限制：%s", cu["user_deny"])

    libs, raw = c.libs()
    if not libs:
        log.error("场馆列表为空：%s", json.dumps(raw, ensure_ascii=False)[:400])
        return 1
    print("\n场馆列表：")
    for lib in libs:
        rt = lib.get("lib_rt") or {}
        print(f"  lib_id={lib.get('lib_id'):<6} type={lib.get('lib_type')} "
              f"open={lib.get('is_open')} 余{rt.get('seats_has')}/{rt.get('seats_total')} "
              f"{rt.get('open_time_str')}-{rt.get('close_time_str')} "
              f"advance={rt.get('advance_booking')}  {lib.get('lib_name')}")

    lib_id = int(cfg.get("lib_id") or 0)
    target = next((x for x in libs if x["lib_id"] == lib_id), None)
    if not target:
        print("\n[!] config.lib_id 未设置或不存在，先在上面挑一个填进 config.json")
        return 0
    lay, raw = c.layout(lib_id, target.get("lib_type"))
    if lay is None:
        log.error("座位图获取失败：%s", json.dumps(raw, ensure_ascii=False)[:400])
        return 1
    seats = lay.get("seats") or []
    from collections import Counter
    print(f"\n座位 {lay.get('seats_total')} 个；seat_status={dict(Counter(x.get('seat_status') for x in seats))} "
          f"status={dict(Counter(x.get('status') for x in seats))}")
    cands = build_candidates(seats, cfg.get("seat_preferences"))
    print(f"偏好命中 {len(cands)} 个，前 10：")
    for s in cands[:10]:
        print("   ", s.get("name"), s.get("key"), "status=", s.get("status"))
    (HERE / "layout.json").write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n完整座位图已存 {HERE / 'layout.json'}")
    return 0


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--check", action="store_true")
    ap.add_argument("--now", action="store_true")
    ap.add_argument("--at", help="覆盖 trigger_time，HH:MM:SS")
    args = ap.parse_args()

    setup_logging()
    cfg = load_config()
    cookie_file = HERE / cfg.get("cookie_file", "cookie.txt")
    if not cookie_file.exists():
        sys.exit(f"[!] 缺少 {cookie_file.name}")
    c = Client(cookie_file.read_text(encoding="utf-8"))

    if args.check:
        return cmd_check(cfg, c)

    if not int(cfg.get("lib_id") or 0):
        sys.exit("[!] config.json 里 lib_id 还没填，先跑 --check")

    me = c.me()
    if err_code(me):
        notify(cfg, "Cookie 失效", f"{err_msg(me)}，请更新 cookie.txt")
        return 2
    cu = ((me.get("data") or {}).get("userAuth") or {}).get("currentUser") or {}
    log.info("登录有效：%s", cu.get("user_student_name"))

    c.sync_clock()
    lib_id, lib_type = int(cfg["lib_id"]), int(cfg["lib_type"])

    def fetch_candidates():
        lay, raw = c.layout(lib_id, lib_type)
        if lay is None:
            notify(cfg, "座位图获取失败", json.dumps(raw, ensure_ascii=False)[:300])
            return None
        cs = build_candidates(lay.get("seats") or [], cfg.get("seat_preferences"))
        log.info("座位图 %s 个，偏好命中 %d 个", lay.get("seats_total"), len(cs))
        if not cs:
            notify(cfg, "没有可用候选", "检查 seat_preferences 配置")
        return cs or None

    if args.now:
        cands = fetch_candidates()
        return 1 if cands is None else do_grab(cfg, c, cands, "立即")

    hhmmss = args.at or cfg.get("trigger_time", "07:00:00")
    target = datetime.combine(datetime.now().date(), parse_time(hhmmss))
    if datetime.now() > target:
        log.error("已过触发时间 %s，用 --now 立即抢或改 trigger_time", hhmmss)
        return 1
    keep_awake()
    prefetch = int(cfg.get("prefetch_seconds", 90))
    wait_until(target.timestamp() - prefetch - c.offset)
    cands = fetch_candidates()
    if cands is None:
        return 1
    wait_until(target.timestamp() - int(cfg.get("advance_ms", 120)) / 1000.0 - c.offset)
    return do_grab(cfg, c, cands, f"定时 {hhmmss}")


if __name__ == "__main__":
    sys.exit(main())
