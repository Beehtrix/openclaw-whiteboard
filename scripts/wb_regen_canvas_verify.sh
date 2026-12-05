#!/bin/bash
set -u
cd "$(dirname "$0")/.."
PY=/usr/bin/env python3

echo "===== 1. 前置：記錄畫布與拓撲雜湊 ====="
sha256sum data/board_state.json data/board_topology.json | tee /tmp/wb_hash_before.txt

echo "===== 2. 備份現行 canvas_output.html ====="
cp data/canvas_output.html "data/canvas_output.html.bak-$(date +%Y%m%d-%H%M%S)"
ls -l data/canvas_output.html*

echo "===== 3. 舊檔的 revision 標記 ====="
grep -oE "revision[^0-9]*[0-9]+" data/canvas_output.html | head -2

echo "===== 4. 重跑產生器（原子寫入） ====="
$PY scripts/wb_build_canvas.py 2>&1 | tail -6
echo "build rc=$?"

echo "===== 5. 唯讀驗證器 ====="
$PY scripts/wb_check_canvas.py 2>&1 | tail -20
echo "check rc=$?"

echo "===== 6. 新檔的 revision 標記 ====="
grep -oE "revision[^0-9]*[0-9]+" data/canvas_output.html | head -3
ls -l data/canvas_output.html

echo "===== 7. 後置：畫布與拓撲雜湊是否被改動 ====="
sha256sum data/board_state.json data/board_topology.json > /tmp/wb_hash_after.txt
if diff -q /tmp/wb_hash_before.txt /tmp/wb_hash_after.txt > /dev/null; then
  echo "PASS 畫布與拓撲檔未被寫入（雜湊一致）"
else
  echo "FAIL 畫布或拓撲檔被改動："
  diff /tmp/wb_hash_before.txt /tmp/wb_hash_after.txt
fi

echo "===== 8. 線上畫布仍為 rev 110 / 21 元素 ====="
TOKEN=$(grep -oP "(?<=^WHITEBOARD_TOKEN=).*" ~/.config/openclaw/whiteboard.env)
curl -s -H "Authorization: Bearer $TOKEN" http://127.0.0.1:18790/api/board/state | $PY -c "import json,sys; d=json.load(sys.stdin); a=[e for e in d['elements'] if not e.get('isDeleted')]; print('rev', d['revision'], 'alive', len(a))"

echo "===== 9. /canvas 端點是否供應新版 ====="
curl -s -o /tmp/wb_canvas_served.html -w "HTTP %{http_code}\n" --max-time 10 "http://127.0.0.1:18790/canvas?token=$TOKEN"
grep -oE "revision[^0-9]*[0-9]+" /tmp/wb_canvas_served.html | head -2
