#!/bin/bash
set -u
echo "=== A. hooks auth test (safe: empty message -> expect 400, NOT 401) ==="
TOKEN=$(grep -E "^OPENCLAW_HOOKS_TOKEN=" "$HOME/.env" | head -1 | cut -d= -f2- | tr -d '"'"'"' \r')
if [ -z "$TOKEN" ]; then
  echo "TOKEN NOT FOUND in ~/.env"
else
  echo -n "POST /hooks/agent (valid token, empty message) -> "
  curl -s -o /tmp/hook_probe.txt -w "%{http_code}\n" --max-time 15 -X POST \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d '{"message":""}' "http://127.0.0.1:18789/hooks/agent"
  echo -n "body: "; head -c 300 /tmp/hook_probe.txt; echo
  echo -n "POST /hooks/agent (valid token, bad agentId) -> "
  curl -s -o /tmp/hook_probe2.txt -w "%{http_code}\n" --max-time 15 -X POST \
    -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
    -d '{"message":"probe-only","agentId":"__nonexistent_agent__"}' "http://127.0.0.1:18789/hooks/agent"
  echo -n "body: "; head -c 300 /tmp/hook_probe2.txt; echo
fi

echo
echo "=== B. CDN assets (follow redirects) ==="
for u in "https://unpkg.com/react@18/umd/react.production.min.js" \
         "https://unpkg.com/react-dom@18/umd/react-dom.production.min.js" \
         "https://unpkg.com/@excalidraw/excalidraw@0.17.6/dist/excalidraw.production.min.js" \
         "https://cdn.tailwindcss.com"; do
  echo -n "$u -> "
  curl -sL -o /tmp/asset.js -w "code=%{http_code} size=%{size_download} " --max-time 30 "$u"
  grep -c "ExcalidrawLib" /tmp/asset.js 2>/dev/null | head -1 | tr '\n' ' '
  echo ""
done

echo
echo "=== C. FastAPI install feasibility (throwaway venv) ==="
rm -rf /tmp/wb_probe_venv
"$HOME/.local/bin/python3.12" -m venv /tmp/wb_probe_venv 2>&1 | tail -3
/tmp/wb_probe_venv/bin/pip install -q --disable-pip-version-check fastapi uvicorn httpx pydantic 2>&1 | tail -5
echo "install exit: $?"
/tmp/wb_probe_venv/bin/python -c "import fastapi,uvicorn,httpx,pydantic;print('fastapi',fastapi.__version__,'| uvicorn',uvicorn.__version__,'| httpx',httpx.__version__,'| pydantic',pydantic.VERSION)" 2>&1 | tail -3
rm -rf /tmp/wb_probe_venv
