#!/usr/bin/env python3
"""瀏覽器層驗證：視角分頁的「Control UI 入口（現行）」是否真的可見、可操作。

用 CDP（Chrome 9222）而非 playwright（未安裝）：
- 開啟測試實例的白板頁（獨立 port／獨立資料目錄，不碰線上畫布）
- 以結構化查詢確認 dock 內確實有該區塊標題（不靠整段字串比對）
- 確認區塊顯示的是後端回傳的現行網址（含 token），不是前端寫死的字串
- 實際點「複製現行入口網址」→ 確認真的觸發（toast 出現且含網址）
- 驗證完關閉分頁（避免留下 stale 分頁造成 revision race）

用法：wb_verify_portal_url_browser.py <base_url> <token> <expected_url>
"""
from __future__ import annotations

import asyncio
import json
import sys
import urllib.request

import websockets

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18795"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token"
EXPECT = sys.argv[3] if len(sys.argv) > 3 else ""
CDP = "http://127.0.0.1:9222"

ok = True


def check(label, cond, detail=""):
    global ok
    if cond:
        print("  PASS  " + label)
    else:
        ok = False
        print("  FAIL  " + label + ("  " + str(detail) if detail else ""))


async def main() -> int:
    global ok
    with urllib.request.urlopen(CDP + "/json/version", timeout=10) as r:
        ws_url = json.loads(r.read())["webSocketDebuggerUrl"]

    async with websockets.connect(ws_url, max_size=64 * 1024 * 1024) as ws:
        msg_id = 0

        async def send(method, params=None, session=None):
            nonlocal msg_id
            msg_id += 1
            payload = {"id": msg_id, "method": method, "params": params or {}}
            if session:
                payload["sessionId"] = session
            await ws.send(json.dumps(payload))
            while True:
                raw = json.loads(await asyncio.wait_for(ws.recv(), timeout=60))
                if raw.get("id") == msg_id:
                    if "error" in raw:
                        raise RuntimeError("%s: %s" % (method, raw["error"]))
                    return raw.get("result", {})

        async def evaluate(session, expr):
            res = await send(
                "Runtime.evaluate",
                {"expression": expr, "returnByValue": True, "awaitPromise": True},
                session,
            )
            if res.get("exceptionDetails"):
                raise RuntimeError(json.dumps(res["exceptionDetails"])[:300])
            return res.get("result", {}).get("value")

        # 剪貼簿權限：不給的話 navigator.clipboard.writeText 會懸住不 resolve，
        # toast 就不會出現（這是環境問題，不是功能問題）。
        try:
            await send(
                "Browser.grantPermissions",
                {
                    "origin": BASE,
                    "permissions": ["clipboardReadWrite", "clipboardSanitizedWrite"],
                },
            )
            print("  ....  已授予剪貼簿權限")
        except Exception as exc:
            print("  ....  授予剪貼簿權限失敗（將以容錯方式驗證）:", exc)

        target = await send("Target.createTarget", {"url": BASE + "/board?token=" + TOKEN})
        tid = target["targetId"]
        attached = await send("Target.attachToTarget", {"targetId": tid, "flatten": True})
        session = attached["sessionId"]

        try:
            await send("Runtime.enable", {}, session)
            await send("Page.enable", {}, session)

            mounted = False
            for _ in range(60):
                await asyncio.sleep(0.5)
                ready = await evaluate(
                    session,
                    "(function(){var d=document.querySelector('#wb-dock');"
                    "var c=document.querySelector('canvas');"
                    "return !!(d && c);})()",
                )
                if ready:
                    mounted = True
                    break
            check("白板頁已掛載（dock + canvas）", mounted)

            await evaluate(
                session,
                "(function(){var b=[].slice.call(document.querySelectorAll('.dock-tab'))"
                ".filter(function(x){return x.textContent.trim()==='視角';})[0];"
                "if(b) b.click(); return !!b;})()",
            )
            await asyncio.sleep(1.2)

            titles = await evaluate(
                session,
                "Array.prototype.slice.call("
                "document.querySelectorAll('#wb-dock .dock-title')"
                ").map(function(e){return e.textContent;})",
            )
            print("  ....  dock 區塊標題:", titles)

            has_section = any(
                isinstance(t, str) and t.replace(" ", "").startswith("ControlUI")
                for t in (titles or [])
            )
            check("視角分頁有「Control UI 入口」區塊標題", has_section, titles)

            body = await evaluate(session, "document.body.innerText")
            if EXPECT:
                check("顯示的是後端回傳的現行網址（含 token）", EXPECT in body, "預期: " + EXPECT)
                check("現行網址含 openclaw_portal token", "openclaw_portal=" in body)

            clicked = await evaluate(
                session,
                "(function(){var b=[].slice.call(document.querySelectorAll('button'))"
                ".filter(function(x){return x.textContent.indexOf('複製現行入口網址')>=0;})[0];"
                "if(!b) return false; b.click(); return true;})()",
            )
            check("「複製現行入口網址」按鈕存在且可點", clicked)

            toast = ""
            for _ in range(20):
                await asyncio.sleep(0.25)
                toast = await evaluate(
                    session, "(document.querySelector('#toast')||{}).innerText || ''"
                )
                if toast:
                    break
            check("點擊後 toast 出現（複製有回饋）", bool(toast) and ("複製" in toast), "toast=" + repr(toast))
            if EXPECT:
                check("toast 內含現行網址", EXPECT in toast, "toast=" + repr(toast))

            check("固定入口區塊仍在（既有功能未回歸）", "固定入口" in body)
        finally:
            await send("Target.closeTarget", {"targetId": tid})

    print("RESULT:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
