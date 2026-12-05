#!/usr/bin/env python3
"""決定性驗證：圖片檔案（files）在白板前端的完整管線。

0.17.6 bundle 實測 + 像素級驗證所得：
- 二進位檔存在獨立的 this.files；updateScene 忽略 files
- 寫入唯一途徑 api.addFiles([...])；讀出 api.getFiles()
- exportToCanvas 的 files 是選項物件的頂層鍵（不帶 → 圖片整個被丟掉）

驗證：
1. getFiles() 的 dataURL 型別（決定 sync 能否上傳）
2. 插入圖片 → sync 上傳 → 伺服器端檔案庫真的有檔案
3. 重載頁面 → 圖片元素仍在、getFiles() 仍有內容（不是破圖）
4. PNG 匯出含圖片（像素級：數紅像素）

用法：wb_verify_files_pipeline.py <base_url> <token>
"""
from __future__ import annotations

import asyncio
import json
import sys
import urllib.request

import websockets

BASE = sys.argv[1] if len(sys.argv) > 1 else "http://127.0.0.1:18795"
TOKEN = sys.argv[2] if len(sys.argv) > 2 else "test-token"
CDP = "http://127.0.0.1:9222"

RED_PNG = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAgAAAAICAYAAADED76LAAAAFUlEQVR42mP8z8BQz0AEYBxV"
    "SF+FjAxQFY4QqczqKgAAAABJRU5ErkJggg=="
)


def api_get(path):
    req = urllib.request.Request(
        BASE + path, headers={"Authorization": "Bearer " + TOKEN}
    )
    with urllib.request.urlopen(req, timeout=30) as r:
        return json.loads(r.read())


async def main() -> int:
    ok = True

    def check(label, cond, detail=""):
        nonlocal ok
        if cond:
            print("  PASS  " + label)
        else:
            ok = False
            print("  FAIL  " + label + ("  " + str(detail) if detail else ""))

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
                raise RuntimeError(json.dumps(res["exceptionDetails"])[:400])
            return res.get("result", {}).get("value")

        target = await send(
            "Target.createTarget", {"url": BASE + "/board?token=" + TOKEN}
        )
        tid = target["targetId"]
        attached = await send(
            "Target.attachToTarget", {"targetId": tid, "flatten": True}
        )
        session = attached["sessionId"]

        try:
            await send("Page.enable", {}, session)
            await send("Runtime.enable", {}, session)

            ready = False
            for _ in range(60):
                await asyncio.sleep(1)
                try:
                    ready = await evaluate(
                        session,
                        "!!(window.__wbExcalidraw && window.ExcalidrawLib)",
                    )
                except Exception:
                    ready = False
                if ready:
                    break
            check("白板頁載入完成", bool(ready))
            if not ready:
                return 1
            await asyncio.sleep(4)

            print()
            print("== 探測：getFiles() 資料形狀 ==")
            probe = await evaluate(
                session,
                """(() => {
                    const api = window.__wbExcalidraw;
                    const id = 'shape_probe';
                    if (typeof api.addFiles !== 'function') { return {noAddFiles: true}; }
                    api.addFiles([{id: id, mimeType: 'image/png',
                        dataURL: '%s', created: Date.now()}]);
                    const files = api.getFiles ? api.getFiles() : {};
                    const meta = files[id];
                    return {
                        hasAddFiles: true,
                        keys: Object.keys(files),
                        dataUrlType: meta ? typeof meta.dataURL : 'none',
                        isDataUrl: !!(meta && String(meta.dataURL).indexOf('data:') === 0),
                        mimeType: meta ? meta.mimeType : null
                    };
                })()""" % RED_PNG,
            )
            print("   ", json.dumps(probe, ensure_ascii=False))
            check("api.addFiles 存在（0.17.6 唯一寫入途徑）",
                  bool(probe.get("hasAddFiles")), probe)
            check("getFiles() 的 dataURL 是 data: 字串（sync 才能上傳）",
                  bool(probe.get("isDataUrl")), probe)

            print()
            print("== 管線：插入圖片 → sync 上傳 → 伺服器檔案庫 ==")
            ins = await evaluate(
                session,
                """(() => {
                    const api = window.__wbExcalidraw;
                    const app = api.getAppState();
                    const els = (api.getSceneElements() || []).filter(e => !e.isDeleted);
                    const fileId = 'persist_file';
                    const el = {
                        id: 'persist_el', type: 'image', x: 60, y: 60,
                        width: 160, height: 160, angle: 0,
                        strokeColor: '#868e96', backgroundColor: 'transparent',
                        fillStyle: 'solid', strokeWidth: 1, strokeStyle: 'solid',
                        roughness: 1, opacity: 100, groupIds: [], frameId: null,
                        roundness: null, seed: 61, version: 1, versionNonce: 61,
                        isDeleted: false, updated: Date.now(), link: null,
                        locked: false, boundElements: [], fileId: fileId,
                        status: 'saved', scale: [1, 1]
                    };
                    api.updateScene({elements: els.concat([el]), appState: app});
                    if (typeof api.addFiles === 'function') {
                        api.addFiles([{id: fileId, mimeType: 'image/png',
                            dataURL: '%s', created: Date.now()}]);
                    }
                    return {fileId: fileId, elId: el.id};
                })()""" % RED_PNG,
            )
            check("前端插入圖片元素 + addFiles 成功",
                  bool(ins and ins.get("fileId")), ins)
            file_id = ins["fileId"]

            server_files = {}
            for _ in range(45):
                await asyncio.sleep(1)
                try:
                    server_files = api_get("/api/board/state").get("files") or {}
                except Exception:
                    server_files = {}
                if file_id in server_files:
                    break
            check("sync 自動把圖片檔案上傳到伺服器端檔案庫",
                  file_id in server_files, list(server_files.keys()))
            check("上傳內容是完整 dataURL",
                  bool(file_id in server_files and str(server_files[file_id].get("dataURL", "")).startswith("data:")),
                  server_files.get(file_id))

            print()
            print("== 管線：重載後圖片仍在（不是破圖） ==")
            await send("Page.reload", {"ignoreCache": True}, session)
            ready = False
            for _ in range(60):
                await asyncio.sleep(1)
                try:
                    ready = await evaluate(
                        session,
                        "!!(window.__wbExcalidraw && window.ExcalidrawLib)",
                    )
                except Exception:
                    ready = False
                if ready:
                    break
            check("重載後白板頁就緒", bool(ready))
            await asyncio.sleep(5)

            after = await evaluate(
                session,
                """(() => {
                    const api = window.__wbExcalidraw;
                    const els = (api.getSceneElements() || []).filter(e => !e.isDeleted);
                    const img = els.find(e => e.type === 'image');
                    const files = api.getFiles ? api.getFiles() : {};
                    const fid = img ? img.fileId : null;
                    return {
                        elementCount: els.length,
                        hasImage: !!img,
                        fileId: fid,
                        fileKeys: Object.keys(files),
                        hasFileContent: !!(fid && files[fid] && files[fid].dataURL)
                    };
                })()""",
            )
            check("重載後畫布仍有圖片元素", bool(after.get("hasImage")), after)
            check("重載後 getFiles() 仍保有該檔案",
                  file_id in (after.get("fileKeys") or []), after.get("fileKeys"))
            check("重載後圖片有檔案內容（不是破圖）",
                  bool(after.get("hasFileContent")), after)

            state = api_get("/api/board/state")
            check("state 端點回傳該圖片元素",
                  "persist_el" in {e["id"] for e in state["elements"]},
                  [e["id"] for e in state["elements"]][:8])
            check("state 端點回傳該圖片檔案",
                  file_id in (state.get("files") or {}),
                  list((state.get("files") or {}).keys()))

            print()
            print("== 管線：PNG 匯出含圖片（像素級） ==")
            png = await evaluate(
                session,
                """(async () => {
                    const L = window.ExcalidrawLib;
                    const api = window.__wbExcalidraw;
                    const els = api.getSceneElements().filter(e => !e.isDeleted);
                    const files = api.getFiles ? api.getFiles() : {};
                    const countRed = (canvas) => {
                        const d = canvas.getContext('2d')
                            .getImageData(0, 0, canvas.width, canvas.height).data;
                        let n = 0;
                        for (let i = 0; i < d.length; i += 4) {
                            if (d[i+3] > 40 && d[i] > 200 && d[i]-d[i+1] > 40
                                && d[i]-d[i+2] > 40) { n++; }
                        }
                        return n;
                    };
                    const c = await L.exportToCanvas({
                        elements: els, appState: api.getAppState(), files: files,
                        exportBackground: true, exportScale: 1, mimeType: 'image/png'
                    });
                    return {withFiles: countRed(c), fileKeys: Object.keys(files)};
                })()""",
            )
            check("PNG 匯出（含 files）有紅像素 → 圖片沒被丟掉",
                  (png.get("withFiles") or 0) > 0, png)

        finally:
            try:
                await send("Target.closeTarget", {"targetId": tid})
            except Exception:
                pass

    print()
    print("RESULT: " + ("PASS" if ok else "FAIL"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
