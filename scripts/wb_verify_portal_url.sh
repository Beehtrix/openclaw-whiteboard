#!/bin/bash
set -u
WS="$(cd "$(dirname "$0")/.." && pwd)"
cd "${OPENCLAW_WORKSPACE:-$HOME/.openclaw/workspace}"
TOKEN=$(grep -oP "(?<=^WHITEBOARD_TOKEN=).*" ~/.config/openclaw/whiteboard.env)

echo "===== 1. 重啟白板服務（載入新端點） ====="
systemctl --user restart openclaw-whiteboard.service
sleep 4
systemctl --user is-active openclaw-whiteboard.service

echo "===== 2. 新端點（此時應尚未有網址） ====="
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/portal-url
echo

echo "===== 3. 觸發自癒 hook（owner 回合） ====="
/usr/bin/env python3 "$WS/scripts/wb_hook_portal_heal.py" 2>&1 | tail -25

echo "===== 4. 落地檔 ====="
cat "$WS/data/portal_url.json" 2>/dev/null || echo "（無檔案）"

echo "===== 5. 端點回傳 ====="
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/portal-url
echo

echo "===== 6. 畫布未受影響 ====="
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/state | python3 -c "import json,sys; d=json.load(sys.stdin); a=[e for e in d[chr(39)+chr(39)] ]" 2>/dev/null || true
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/state | python3 -c "import json,sys; d=json.load(sys.stdin); a=[e for e in d['elements'] if not e.get('isDeleted')]; print('rev', d['revision'], 'alive', len(a))"

echo "===== 7. data/ 是否被 git 忽略 ====="
git check-ignore -v openclaw_whiteboard/data/portal_url.json || echo "（未被忽略！）"