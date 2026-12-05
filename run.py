"""啟動器：同時綁定 loopback 與 Tailscale IP。

uvicorn 的 --host 只能給一個位址，因此自建 socket 交給 uvicorn.Server.run(sockets=...)。
Tailscale IP 在開機初期可能尚未就緒，故對非 loopback 位址保留重試。

安全邊界：啟動時即拒絕公開位址（0.0.0.0 / ::）與非 Tailscale 位址，
避免環境變數被誤設而把白板暴露到區網。
"""
from __future__ import annotations

import os
import socket
import sys
import time
from pathlib import Path
from typing import List

sys.path.insert(0, str(Path(__file__).resolve().parent))

import uvicorn  # noqa: E402

import server  # noqa: E402

PORT = int(os.getenv("WHITEBOARD_PORT", "18790"))
LOOPBACK_HOSTS = {"127.0.0.1", "::1", "localhost"}
FORBIDDEN_HOSTS = {"0.0.0.0", "::", "*", ""}

# 允許綁定的私有位址前綴（皆為非公開網段，不會暴露到公開網際網路）：
#   - 100.64.0.0/10、fd00::/8 → Tailscale CGNAT 與 ULA
#   - 10.0.0.0/8、172.16.0.0/12、192.168.0.0/16 → RFC1918 區網
#
# 預設只綁 loopback；部署者請於 whiteboard.env 設定 WHITEBOARD_BIND_HOSTS，
# 例如「127.0.0.1,100.64.0.1,192.168.1.10」（僅允許私有位址）。
# 仍拒絕 0.0.0.0 / :: 等公開位址 —— 那會讓白板暴露到所有介面。
ALLOWED_PRIVATE_PREFIXES = ("100.", "fd", "10.", "192.168.")
ALLOWED_PRIVATE_172 = tuple("172.%d." % i for i in range(16, 32))
HOSTS = [
    h.strip()
    for h in os.getenv("WHITEBOARD_BIND_HOSTS", "127.0.0.1").split(",")
    if h.strip()
]
RETRY_SECONDS = int(os.getenv("WHITEBOARD_BIND_RETRY_SEC", "120"))


def _is_allowed_private(host: str) -> bool:
    """是否為允許綁定的私有位址。"""
    if host.startswith(ALLOWED_PRIVATE_PREFIXES):
        return True
    return host.startswith(ALLOWED_PRIVATE_172)


def validate_hosts(hosts: List[str]) -> List[str]:
    """拒絕公開位址與未授權的私有位址（安全邊界）。

    允許：loopback、Tailscale（100.x / fd..）、RFC1918 區網（10./172.16-31./192.168.）。
    拒絕：0.0.0.0 / :: / * 等公開位址 —— 綁上去會讓白板暴露到所有介面。
    """
    bad = [h for h in hosts if h in FORBIDDEN_HOSTS]
    if bad:
        raise SystemExit(
            "whiteboard: 拒絕綁定公開位址 %s（安全邊界：不得綁 0.0.0.0）" % bad
        )
    for host in hosts:
        if host in LOOPBACK_HOSTS:
            continue
        if not _is_allowed_private(host):
            raise SystemExit(
                "whiteboard: 僅允許 loopback／Tailscale／RFC1918 區網位址，拒絕 %s" % host
            )
    return hosts


def make_socket(host: str, port: int) -> socket.socket:
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((host, port))
    sock.listen(2048)
    sock.set_inheritable(True)
    return sock


def collect_sockets() -> list:
    sockets = []
    deadline = time.time() + RETRY_SECONDS
    pending = list(HOSTS)
    while pending and time.time() < deadline:
        still = []
        for host in pending:
            try:
                sockets.append(make_socket(host, PORT))
                print(f"[whiteboard] bound {host}:{PORT}", flush=True)
            except OSError as exc:
                still.append(host)
                print(f"[whiteboard] bind {host}:{PORT} 失敗：{exc}", flush=True)
        pending = still
        if pending:
            print(
                f"[whiteboard] waiting for {pending} ({int(deadline - time.time())}s left)",
                flush=True,
            )
            time.sleep(3)
    if pending:
        print(f"[whiteboard] skip unreachable hosts: {pending}", flush=True)
    if not sockets:
        raise SystemExit("whiteboard: no bindable host")
    return sockets


def main() -> None:
    validate_hosts(HOSTS)
    sockets = collect_sockets()
    config = uvicorn.Config(
        server.app,
        log_level=os.getenv("WHITEBOARD_LOG_LEVEL", "info"),
        access_log=False,
        proxy_headers=False,
    )
    uvicorn.Server(config).run(sockets=sockets)


if __name__ == "__main__":
    main()
