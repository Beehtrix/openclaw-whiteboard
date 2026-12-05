"""建立白板服務的專屬環境檔。

從 ~/.env 取出 OPENCLAW_HOOKS_TOKEN（Gateway 會把這個變數名從 exec 子行程環境剔除，
所以只能從檔案讀），另外產生 WHITEBOARD_TOKEN，寫入 0600 的專屬 env 檔。
不整份載入 ~/.env，避免把全部 API key 灌進對外 HTTP 服務。

安全注意：權杖**不印到 stdout**（P1-2）。需要查看時請自行
`cat ~/.config/openclaw/whiteboard.env`（檔案權限 0600）。
"""
from __future__ import annotations

import os
import re
import secrets
import stat
from pathlib import Path

ENV_FILE = Path.home() / ".env"
TARGET_DIR = Path.home() / ".config" / "openclaw"
TARGET = TARGET_DIR / "whiteboard.env"

TOKEN_RE = re.compile(r"^\s*OPENCLAW_HOOKS_TOKEN\s*=\s*(.*)$", re.MULTILINE)


def read_hooks_token() -> str:
    if not ENV_FILE.exists():
        raise SystemExit("找不到 ~/.env，無法取得 OPENCLAW_HOOKS_TOKEN")
    m = TOKEN_RE.search(ENV_FILE.read_text(encoding="utf-8"))
    if not m:
        raise SystemExit("~/.env 內找不到 OPENCLAW_HOOKS_TOKEN")
    value = m.group(1).strip().strip("'\"").strip()
    if not value:
        raise SystemExit("~/.env 的 OPENCLAW_HOOKS_TOKEN 是空值")
    return value


def read_existing_board_token() -> str:
    if not TARGET.exists():
        return ""
    for line in TARGET.read_text(encoding="utf-8").splitlines():
        if line.startswith("WHITEBOARD_TOKEN="):
            return line.split("=", 1)[1].strip()
    return ""


def write_secret_file(path: Path, content: str) -> None:
    """以 0600 建立/覆寫檔案（不經由 world-readable 的短暫空窗）。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(str(path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, stat.S_IRUSR | stat.S_IWUSR)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(content)
    os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)


def main() -> None:
    hooks_token = read_hooks_token()
    board_token = read_existing_board_token() or secrets.token_urlsafe(32)

    content = (
        "# OpenClaw 互動白板服務專屬環境檔（勿手改，請重跑 scripts/setup_env.py）\n"
        f"OPENCLAW_HOOKS_TOKEN={hooks_token}\n"
        f"WHITEBOARD_TOKEN={board_token}\n"
        "OPENCLAW_GATEWAY_URL=http://127.0.0.1:18789\n"
        "OPENCLAW_HOOK_PATH=/hooks/whiteboard\n"
        "WHITEBOARD_PORT=18790\n"
        "WHITEBOARD_BIND_HOSTS=127.0.0.1\n"
    )
    write_secret_file(TARGET, content)

    print("env file:", TARGET)
    print("mode:", oct(TARGET.stat().st_mode & 0o777))
    print("hooks token: 已寫入（長度 %d）" % len(hooks_token))
    print("board token: 已寫入（長度 %d，值不在此輸出）" % len(board_token))


if __name__ == "__main__":
    main()
