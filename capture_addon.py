# -*- coding: utf-8 -*-
"""mitmdump 抓包插件：只把 traceint 的请求头/Cookie/响应落到 capture.log。

用法（微信要能走系统代理）：
    mitmdump -s capture_addon.py --listen-port 8080
抓完后从 capture.log 里取 `Cookie:` 那一行，去掉逗号分隔符后写进 cookie.txt。
"""
import time
from pathlib import Path

from mitmproxy import http

HERE = Path(__file__).resolve().parent
LOG = str(HERE / "capture.log")
RESP = str(HERE / "capture_resp.log")


def request(flow: http.HTTPFlow) -> None:
    host = flow.request.pretty_host
    if "traceint.com" not in host:
        return
    try:
        with open(LOG, "a", encoding="utf-8") as f:
            f.write(f"\n=== {time.strftime('%Y-%m-%d %H:%M:%S')} ===\n")
            f.write(f"{flow.request.method} {flow.request.pretty_url}\n")
            for k, v in flow.request.headers.items():
                f.write(f"{k}: {v}\n")
            if flow.request.content:
                f.write(f"body: {flow.request.get_text(strict=False)[:2000]}\n")
    except Exception:
        pass


def response(flow: http.HTTPFlow) -> None:
    if "traceint.com" not in flow.request.pretty_host:
        return
    try:
        text = flow.response.get_text(strict=False) or ""
        with open(RESP, "a", encoding="utf-8") as f:
            f.write(f"\n=== {flow.request.method} {flow.request.pretty_url} -> {flow.response.status_code} ===\n")
            f.write(text[:300000])
            f.write("\n")
    except Exception:
        pass
