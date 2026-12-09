#!/usr/bin/env python
# -*- coding: utf-8 -*-
"""我去图书馆(traceint) 只读探针。

用法:
    1. 把抓包得到的完整 Cookie 写进同目录 cookie.txt（一行）
    2. py -I probe.py            # 列出所有场馆并打印规则/座位图样例
       py -I probe.py <lib_id>   # 指定场馆

不发送任何预约/取消请求。
"""
import json
import pathlib
import sys
from collections import Counter

import requests

try:  # Git Bash / mintty 下按 UTF-8 输出，避免中文乱码
    sys.stdout.reconfigure(encoding="utf-8")
    sys.stderr.reconfigure(encoding="utf-8")
except Exception:
    pass

API = "https://wechat.v2.traceint.com/index.php/graphql/"
HERE = pathlib.Path(__file__).resolve().parent
COOKIE_FILE = HERE / "cookie.txt"

UA = (
    "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Mobile/15E148 "
    "MicroMessenger/8.0.47 NetType/WIFI Language/zh_CN"
)

Q_ME = """query getCurrentUser {
  userAuth { currentUser {
    user_id user_nick user_student_no user_student_name
    user_sch user_sch_id area_name
    user_deny { deny_deadline deny_reason }
    sch { sch_id sch_name }
  } }
}"""

Q_LIBS = """query list {
  userAuth { reserve { libs(libType: -1) {
    lib_id lib_name lib_floor lib_type is_open lib_comment
    lib_rt {
      seats_total seats_used seats_booking seats_has
      reserve_ttl open_time open_time_str close_time close_time_str advance_booking
    }
  } } }
}"""

Q_RULE = """query libRule($libId: Int!) {
  userAuth { reserve { libRule(libId: $libId) {
    advance_booking open_time open_time_str close_time close_time_str
    lib_seat_ttl lib_hold_ttl lib_renew_time
  } } }
}"""

Q_LAYOUT = """query libLayout($libId: Int, $libType: Int) {
  userAuth { reserve { libs(libType: $libType, libId: $libId) {
    lib_layout {
      seats_total seats_booking seats_used max_x max_y
      seats { x y key type name seat_status status }
    }
  } } }
}"""


def fail(msg):
    print(f"[!] {msg}")
    sys.exit(1)


def load_session():
    if not COOKIE_FILE.exists():
        fail(f"缺少 {COOKIE_FILE.name}：把抓到的完整 Cookie 写进去（一行）")
    raw = COOKIE_FILE.read_text(encoding="utf-8").strip()
    if not raw:
        fail("cookie.txt 是空的")
    s = requests.Session()
    s.headers.update({
        "User-Agent": UA,
        "Content-Type": "application/json",
        "Origin": "https://web.traceint.com",
        "Referer": "https://web.traceint.com/",
        "App-Version": "2.0.0",
    })
    for part in raw.replace("\n", ";").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            s.cookies.set(k.strip(), v.strip(), domain="wechat.v2.traceint.com")
    return s


def gql(s, name, query, variables=None):
    payload = {"operationName": name, "query": query, "variables": variables or {}}
    r = s.post(API, json=payload, timeout=20)
    try:
        j = r.json()
    except ValueError:
        fail(f"非 JSON 响应 HTTP {r.status_code}: {r.text[:300]}")
    if "errors" in j:
        return j
    return j


def main():
    s = load_session()

    me = gql(s, "getCurrentUser", Q_ME)
    if "errors" in me:
        e = me["errors"][0] if me["errors"] else {}
        fail(f"Cookie 无效或已过期：{e.get('msg')} (code={e.get('code')})")
    cu = (me.get("data") or {}).get("userAuth", {})
    cu = (cu or {}).get("currentUser", {}) or {}
    print(f"[+] 登录有效：{cu.get('user_student_name')} / {cu.get('user_student_no')} "
          f"@ {cu.get('user_sch')}  (sch_id={cu.get('user_sch_id')})")
    if cu.get("user_deny"):
        print(f"[!] 账号有封禁记录：{cu['user_deny']}")

    libs_resp = gql(s, "list", Q_LIBS)
    libs = (((libs_resp.get("data") or {}).get("userAuth") or {})
            .get("reserve", {}) or {}).get("libs", []) or []
    if not libs:
        fail(f"list 没返回场馆：{json.dumps(libs_resp, ensure_ascii=False)[:500]}")

    print(f"\n[+] 场馆 {len(libs)} 个：")
    for lib in libs:
        rt = lib.get("lib_rt") or {}
        print(f"  lib_id={lib.get('lib_id'):<6} open={lib.get('is_open')} "
              f"type={lib.get('lib_type')}  {lib.get('lib_name')} "
              f"余{rt.get('seats_has')}/{rt.get('seats_total')} "
              f"开放{rt.get('open_time_str')}-{rt.get('close_time_str')} "
              f"advance={rt.get('advance_booking')}")

    if len(sys.argv) > 1:
        lib_id = int(sys.argv[1])
    else:
        lib_id = libs[0]["lib_id"]
    target = next((x for x in libs if x["lib_id"] == lib_id), libs[0])
    lib_type = target.get("lib_type")
    print(f"\n[+] 目标场馆 lib_id={lib_id} type={lib_type} {target.get('lib_name')}")

    rule = gql(s, "libRule", Q_RULE, {"libId": lib_id})
    print("\n[+] 规则：")
    print(json.dumps(rule, ensure_ascii=False, indent=2)[:1500])

    layout = gql(s, "libLayout", Q_LAYOUT, {"libId": lib_id, "libType": lib_type})
    lay = ((((layout.get("data") or {}).get("userAuth") or {})
            .get("reserve", {}) or {}).get("libs") or [{}])[0].get("lib_layout") or {}
    seats = lay.get("seats") or []
    print(f"\n[+] 座位图：{lay.get('seats_total')} 个，已取 {len(seats)}")
    print("    seat_status 分布:", dict(Counter(x.get("seat_status") for x in seats)))
    print("    status 分布     :", dict(Counter(x.get("status") for x in seats)))
    for x in seats[:10]:
        print("    ", json.dumps(x, ensure_ascii=False))

    out = HERE / "layout.json"
    out.write_text(json.dumps(layout, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"\n[+] 完整座位图已存 {out}")


if __name__ == "__main__":
    main()
