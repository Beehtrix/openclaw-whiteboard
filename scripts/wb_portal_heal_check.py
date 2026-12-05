#!/usr/bin/env python3
"""白板入口自癒檢查（systemd timer 每 10 分鐘跑一次）。

背景：
- 官方文件：every portal ends when the Gateway restarts
- Gateway 是 systemd 服務（Restart=always）→ 每次重啟都清空所有 Portal
- Control UI「入口」頁顯示的就是已開啟的 Portal → 重啟後入口消失

流程：
1. Gateway 是否活著（/health）
2. 掃 Gateway 持有的動態 listener，逐個探測是否為「Portal 代理」
   → 找到就什麼都不做（零 token）
3. 找不到 → 呼叫 /hooks/whiteboard 觸發 owner 回合，由回合呼叫 portal 工具重開

如何分辨「Portal 代理」與其他 listener（實測踩過的坑）：
- Gateway 主行程還會持有 Tailscale Serve 保留 port（39631）→ 不是 Portal
- route-owner worker 會為每個 Portal 開一個 Serve port → 不能用 argv 排除
- Gateway 自己的 /board 路由回 Control UI HTML → 不能用它探測
- 唯一可靠：Portal 代理缺 token 時回 401；Tailscale Serve 回 403

退出碼：0 = 入口正常或已觸發自癒；1 = 需要人介入
"""
from __future__ import annotations

import datetime
import os
import pathlib
import subprocess
import sys
import urllib.error
import urllib.request

GATEWAY = os.environ.get("OPENCLAW_GATEWAY_URL", "http://127.0.0.1:18789")
HEAL_SCRIPT = pathlib.Path(__file__).resolve().parent / "wb_hook_portal_heal.py"
LOG = pathlib.Path.home() / ".openclaw" / "workspace" / "logs" / "whiteboard-portal-heal.log"
PROBE_TIMEOUT = 8
PORT_MIN = 30000
PORT_MAX = 60000


def log(msg: str) -> None:
    line = "%s %s" % (datetime.datetime.now().isoformat(timespec="seconds"), msg)
    print(line)
    try:
        LOG.parent.mkdir(parents=True, exist_ok=True)
        with LOG.open("a", encoding="utf-8") as fh:
            fh.write(line + chr(10))
    except Exception:
        pass


def gateway_alive() -> bool:
    try:
        req = urllib.request.Request(GATEWAY + "/health", method="GET")
        with urllib.request.urlopen(req, timeout=10) as r:
            return 200 <= r.status < 300
    except Exception:
        return False


def gateway_pid() -> int:
    try:
        res = subprocess.run(
            ["systemctl", "--user", "show", "-p", "MainPID", "--value",
             "openclaw-gateway.service"],
            capture_output=True, text=True, timeout=15)
        return int((res.stdout or "0").strip() or 0)
    except Exception:
        return 0


def gateway_dynamic_ports() -> list:
    """Gateway 主行程在動態 port 範圍內的 listener。"""
    pid = gateway_pid()
    if not pid:
        return []
    out = set()
    try:
        res = subprocess.run(
            ["ss", "-tlnp"], capture_output=True, text=True, timeout=20)
    except Exception:
        return []
    needle = "pid=%d," % pid
    for line in res.stdout.splitlines():
        if "LISTEN" not in line or needle not in line:
            continue
        for part in line.split():
            if ":" not in part:
                continue
            tail = part.rsplit(":", 1)[-1]
            if tail.isdigit():
                port = int(tail)
                if PORT_MIN <= port <= PORT_MAX:
                    out.add(port)
    return sorted(out)


def is_portal_proxy(port: int) -> bool:
    """該 port 是否為 Portal 代理（缺 token 回 401）。

    - 401 → 是 Portal 代理（路由存在，只缺 token）
    - 403 → 是 Tailscale Serve（不是 Portal）
    - 404/其他 → 不是 Portal
    """
    url = "http://127.0.0.1:%d/board" % port
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=PROBE_TIMEOUT) as r:
            return r.status == 401
    except urllib.error.HTTPError as exc:
        return exc.code == 401
    except Exception:
        return False


def portal_alive() -> bool:
    for port in gateway_dynamic_ports():
        if is_portal_proxy(port):
            log("偵測到 Portal 代理 listener: %d" % port)
            return True
    return False


def main() -> int:
    if not gateway_alive():
        log("Gateway 未回應 → 略過（Gateway 起來後 timer 會再試）")
        return 0

    if portal_alive():
        log("入口正常 → 不動作")
        return 0

    log("找不到 Portal 代理 → 觸發自癒")
    try:
        res = subprocess.run(
            [sys.executable, str(HEAL_SCRIPT)],
            capture_output=True, text=True, timeout=280)
        log("自癒腳本 rc=%s out=%s" % (res.returncode, (res.stdout or "")[:300]))
        return 0 if res.returncode == 0 else 1
    except subprocess.TimeoutExpired:
        log("自癒腳本逾時")
        return 1
    except Exception as exc:
        log("自癒腳本異常: %s" % exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
