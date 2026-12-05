#!/bin/bash
echo "=== HOST / OS ==="
hostname
uname -m
. /etc/os-release 2>/dev/null && echo "$PRETTY_NAME"

echo
echo "=== PYTHON ==="
for p in python3 /usr/bin/python3 "$HOME/.local/bin/python3.12"; do
  if command -v "$p" >/dev/null 2>&1 || [ -x "$p" ]; then
    echo -n "$p -> "; "$p" --version 2>&1
  fi
done
echo -n "venv module: "; python3 -c "import venv; print('ok')" 2>&1
echo -n "pip: "; python3 -m pip --version 2>&1 | head -1

echo
echo "=== PORTS ==="
ss -ltnp 2>/dev/null | grep -E ':(18789|18790|8888|9222)' || echo "none of 18789/18790/8888/9222 listening"

echo
echo "=== OPENCLAW CONFIG (hooks & plugins) ==="
CFG="$HOME/.openclaw/openclaw.json"
if [ -f "$CFG" ]; then
  echo "config size: $(wc -c < "$CFG") bytes"
  python3 - "$CFG" <<'PYEOF'
import json,sys
p=sys.argv[1]
d=json.load(open(p))
print("top-level keys:", sorted(d.keys()))
print("hooks:", json.dumps(d.get("hooks","<ABSENT>"), ensure_ascii=False)[:900])
print("plugins.entries keys:", sorted(d.get("plugins",{}).get("entries",{}).keys()))
PYEOF
else
  echo "NO openclaw.json at $CFG"
fi

echo
echo "=== SKILLS dirs ==="
ls "$HOME/.openclaw/skills" 2>/dev/null | head -60
echo "--- workspace skills ---"
ls "$HOME/.openclaw/workspace/skills" 2>/dev/null | head -60

echo
echo "=== WORKSPACE PATHS ==="
for d in "$HOME/.openclaw/workspace/OpenSpec" "$HOME/.openclaw/workspace/openclaw_whiteboard" "$HOME/.openclaw/workspace/scripts"; do
  if [ -d "$d" ]; then echo "EXISTS: $d"; else echo "missing: $d"; fi
done

echo
echo "=== SYSTEMD USER ==="
loginctl show-user "$(id -un)" 2>/dev/null | grep -i linger || echo "linger query failed"
systemctl --user is-system-running 2>&1 | head -1

echo
echo "=== TAILSCALE ==="
if command -v tailscale >/dev/null 2>&1; then tailscale ip -4 2>&1 | head -3; else echo "no tailscale binary"; fi
hostname -I 2>/dev/null

echo
echo "=== OUTBOUND NET (CDN reachability) ==="
curl -s -o /dev/null -w "unpkg_excalidraw:%{http_code}\n" --max-time 15 "https://unpkg.com/@excalidraw/excalidraw@0.17.6/dist/excalidraw.production.min.js"
curl -s -o /dev/null -w "unpkg_react18:%{http_code}\n" --max-time 15 "https://unpkg.com/react@18/umd/react.production.min.js"
curl -s -o /dev/null -w "tailwind_cdn:%{http_code}\n" --max-time 15 "https://cdn.tailwindcss.com"

echo
echo "=== DISK / CPU ==="
df -h "$HOME" | tail -1
nproc
