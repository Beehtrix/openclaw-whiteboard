---
name: whiteboard-collab
description: Two-way read/write of the OpenClaw interactive whiteboard (Excalidraw) and its deliverable canvas — sticky-note auto-grouping, timeline/s swimlane layouts, batched region comments, board-to-interactive-page export. Use when a [Whiteboard ...] system instruction arrives, or the user asks to plan on the board, organize sticky notes, build a timeline board, process whiteboard comments, or turn the board into a deliverable. / 雙向讀寫 OpenClaw 互動白板與成品畫布。
metadata: { "openclaw": { "emoji": "🗂️" } }
---

# Whiteboard 協作技能

白板是 OpenClaw 與使用者之間的規劃介面。使用者在瀏覽器上畫、框選、下指令；
你在檔案端讀寫同一張白板。**檔案是唯一真實來源**，前端只是視圖。

## 1. 檔案路徑

| 角色 | 路徑 |
|---|---|
| 專案根目錄 | `${WHITEBOARD_HOME}/` |
| 語意拓撲檔（**先讀這個**） | `data/board_topology.json` |
| 白板狀態檔（**由腳本寫回**） | `data/board_state.json` |
| 評論佇列檔 | `data/comments_queue.json` |
| 成品輸出檔 | `data/canvas_output.html` |
| 變更套用腳本（**唯一寫入通道**） | `scripts/apply_board.py` |
| 元素產生器（腳本內部使用） | `elements.py` |
| Portal 宣告（白板入口） | `<workspace>/.openclaw/portals.json`（專案內副本 `openclaw_whiteboard/portals.json`） |

### 1.1 白板入口（Control UI → 入口 / Portals）

白板已註冊為 OpenClaw 的 **Portal**，使用者可在 Control UI 的「入口」頁直接開啟，
不必手打網址。

| 項目 | 值 |
|---|---|
| Portal 工具 | `portal(action="open", port=18790, path="/board", title="OpenClaw 互動白板")` |
| 入口網址 | 由 Gateway 的 Tailscale Serve 提供。**listen port 每次重開 Portal 都會變**，不要寫死網址：先用 `portal(action="list")` 取當下的 `publicUrl`，或用 `portal(action="open", port=18790, path="/board")` 重開（回應會帶 `publicUrl` 與 `tokenQuery`） |
| 白板服務 | systemd 使用者單元 `openclaw-whiteboard.service`（常駐，綁定位址由 `WHITEBOARD_BIND_HOSTS` 決定，預設 127.0.0.1） |

**重要**：Portal 路由在 **Gateway 重啟後即失效**（Portals 是暫時性路由）。
若使用者說「入口不見了 / 入口打不開」，用 `portal(action="open", port=18790, path="/board")` 重新開啟即可；
白板服務本身不需要重啟。

**兩種存取路徑的認證不同**：

| 路徑 | 認證 |
|---|---|
| 入口（Portal，經 Gateway 代理） | Gateway 端以 portal bearer token 驗證；白板信任「來自 loopback 且帶 `x-forwarded-*` 的轉送標頭」 |
| 直接 `http://<主機位址>:18790` | 仍需白板存取權杖（`?token=` 或 `Authorization: Bearer`） |

遠端客戶端自帶 `x-forwarded-*` 標頭**無法**繞過直接路徑的權杖（僅 loopback 對端受信任）。

**固定入口（不經 Portal）**：白板自身固定 port **18790**，
`listenPort` 每次重開 Portal 都會變，**不可當固定入口**。可直接使用：

| 用途 | 網址 |
|---|---|
| 本機 | `http://127.0.0.1:18790/board` |
| 區網 | `http://<區網位址>:18790/board` |
| Tailscale | `http://<tailscale 位址>:18790/board` |

直接路徑仍需白板存取權杖（`?token=` 或 `Authorization: Bearer`）。

## 2. 強制規則

1. **先讀再改**：每次任務先讀 `data/board_topology.json` 與 `data/board_state.json`。
   拓撲檔是精簡語意摘要（sections / nodes / connections），用來省 token；
   狀態檔是完整 Excalidraw 元素，是唯一真實來源。
2. **嚴禁清空整張白板**，除非使用者明確說「清空重畫」。
   既有元素一律保留；只做增量新增／修改。
3. **禁止手寫裸 Excalidraw JSON，禁止直接覆寫 `board_state.json`**。
   所有變更一律寫成 spec JSON，再用腳本套用（見 §2.1）。
4. **不要手動改 `containerId` / `boundElements`**；腳本會用 `elements.py` 維護綁定。
5. **不自行開機、不自行改設定檔**：不動 systemd、不動 `openclaw.json`、
   不建立或修改 cron／automation。
6. **不主動下單**：本技能與交易無關；若使用者同時要求交易，仍走交易 SOP。
7. **【必須】任務結束時寫完成標記**：無論成功或失敗，都要寫入
   `data/task_done.json`，內容為
   ```json
   {"task_id": "<任務編號>", "status": "done", "summary": "<本次變更摘要>"}
   ```
   （失敗時 status 填 `failed` 並附 `error`。）
   任務編號 task_id 會出現在任務訊息的開頭，務必原樣帶回。
   **沒有寫這個檔，白板服務就不會放行下一個排隊任務**，整個白板會卡住。
   這是本技能最容易被漏掉、但影響最大的步驟。

### 2.0 先讀再改（唯讀查詢）

不要手讀整份 `board_state.json`（元素一多就很浪費 token）。先跑唯讀查詢：

```bash
${WHITEBOARD_HOME}/venv/bin/python \
  ${WHITEBOARD_HOME}/scripts/apply_board.py --query-text
```

輸出每個元素的 id／型別／座標／尺寸／文字摘要（`--query` 則輸出 JSON）。
`update` 與 `highlight` 需要**既有元素 id**，這一步就是取得 id 的方式。

### 2.1 寫入流程（唯一合法路徑）

**步驟 1**：把變更寫成 spec 檔（放 `data/` 底下即可，例：`data/pending_spec.json`）：

```json
{
  "revision_base": 12,
  "operations": [
    {"op": "section", "id": "sec_pricing", "title": "定價策略",
     "x": 400, "y": 80, "width": 600, "height": 400},
    {"op": "sticky", "id": "st_a", "text": "測試節點A",
     "x": 430, "y": 150, "width": 180, "height": 120, "color": "#fff3bf"},
    {"op": "box", "id": "b_1", "text": "方塊文字",
     "x": 100, "y": 100, "width": 220, "height": 100,
     "background_color": "#a5d8ff", "stroke_color": "#1971c2", "font_size": 16},
    {"op": "arrow", "id": "ar_1", "from": "st_a", "to": "st_b",
     "x": 610, "y": 210, "width": 120, "height": 0},
    {"op": "delete", "id": "old_sticky_1"}
  ]
}
```

支援的 op：

| op | 用途 | 關鍵欄位 |
|---|---|---|
| `section` | 分區框 | title / x / y / width / height |
| `sticky` | 便利貼 | text / x / y / width / height / color |
| `box` | 方塊 + 綁定文字 | text / x / y / background_color / stroke_color / font_size |
| `arrow` | 連線（需先建立起訖元素） | from / to / x / y |
| `todo` | 待辦清單 | items（字串或 {text,done}）/ title / x / y |
| `code` | 程式碼區塊（等寬字、不自動換行） | code / x / y / width |
| `update` | **就地更新既有元素** | text / x / y / width / height / background_color / stroke_color / opacity / font_size；`"group": true` 時同群組元素跟著位移 |
| `highlight` | 替既有**文字元素**加螢光筆 | id = 文字元素 id |
| `comment` | 建立討論 thread（不動畫布元素） | title / body / element_id / author |
| `delete` | 刪除指定 id | id |

**`update` 只能作用於既有元素**：找不到 id 會直接中止（不會靜默建立同名元素）。
對容器（sticky／box）改 `text` 會自動找到綁定文字並重算換行與版面。
對文字元素改 `font_size` 會一併更新 baseline 相關尺寸。

- `revision_base` 填 `board_topology.json` 的 `revision`（此值即權威的對外 revision；
  正常情況下與 `board_state.json` 的 `revision` 相同）。若期間別人改過，
  腳本會中止並在錯誤訊息中印出「目前 <N>」——**請直接用那個數字重寫 spec**，
  不要用舊值反覆重試。**這是刻意的樂觀鎖，不要略過**。
- 以 element `id` 做 upsert：同 id 已存在就替換，不會產生重複元素。

**步驟 2**：執行（單一指令，不要用複合命令）：

```bash
${WHITEBOARD_HOME}/venv/bin/python \
  ${WHITEBOARD_HOME}/scripts/apply_board.py \
  --spec ${WHITEBOARD_HOME}/data/pending_spec.json
```

**步驟 3**：確認輸出 JSON 的 `revision_after` 與 `elements_after`，
再回覆變更摘要。若腳本報 revision 不符 → 採用錯誤訊息中的「目前 <N>」、
重讀拓撲、重算座標、重寫 spec（一次即可修正，不要反覆重試同一個 base）。

**步驟 4**：寫入完成標記 `data/task_done.json`（見強制規則 7），task_id 必須
與任務訊息開頭的一致。這一步漏掉會讓白板卡住，務必執行。

腳本會自動：套用變更 → revision +1 → 重建拓撲 → 建立快照。
**你不需要自己改 revision，也不需要自己寫 board_state.json。**

### 2.2 原生檔匯入／匯出（互通）

白板可與 Excalidraw 原生檔（`.excalidraw`）雙向互通：

| 方向 | 做法 |
|---|---|
| 匯出 | 瀏覽器「匯出」分頁 →「EXCALIDRAW 原生檔」→「匯出 .excalidraw」 |
| 匯入 | 同分頁的「匯入 .excalidraw 檔案」；或「工具」分頁的匯入入口 |

匯入語意（**只新增不覆蓋**）：

- 匯入元素的 id 會重新編號 → 不可能覆蓋既有元素
- 匯入圖片的 fileId 也會重新編號 → 不可能蓋掉既有圖片
- 匯入內容平移到既有內容右側（間隔 80）→ 不會疊在一起
- 損壞或超量的檔案會被拒絕（400／413），畫布不受影響

圖片檔案存在伺服器端檔案庫（`data/files.json`），重載頁面後仍在；
匯出時會一併帶出（`files` 頂層欄位）。

若需要程式化處理，用端點：

```bash
# 匯出（原生檔）
curl -H "Authorization: Bearer $WHITEBOARD_TOKEN" \
  http://127.0.0.1:18790/api/board/export/excalidraw -o board.excalidraw

# 匯入（原生檔；只新增不覆蓋）
curl -X POST -H "Authorization: Bearer $WHITEBOARD_TOKEN" \
  -H "Content-Type: application/json" \
  --data-binary @board.excalidraw \
  http://127.0.0.1:18790/api/board/import/excalidraw
```

## 3. 排版演算法

### 便利貼自動歸類（Clustering）
- 依語意相近度分組。
- 每組建立分區框：寬度 `>= 520`、高度 `>= 360`（**必須**大於此門檻，
  否則伺服端拓撲重建會把分區誤判成便利貼節點）。
- 分區框用 `section` op，標題由 `title` 指定。
- 組內便利貼以 2 欄網格排入框內，間距 `24px`（便利貼寬 180、高 120）。

### 時間軸看板（Timeline / Swimlane）
- X 軸頂部橫向排列階段或週次標題，每欄寬度 `260px`。
- Y 軸左側排列負責人或模組泳道，每列高度 `160px`。
- 任務卡片精準放入對應交叉格；卡片用 `sticky` op，階段標題用 `box` op。

## 4. 任務流程

### Ask 任務（使用者框選或全白板下指令）
1. 讀 `data/board_topology.json` 與 `data/board_state.json`。
2. 依指令規劃新元素（座標要避開既有元素）。
3. 寫 spec → 執行 `apply_board.py`。
4. 回覆摘要：新增／修改了哪些元素、放在哪個分區。
5. 寫入完成標記 `data/task_done.json`（見強制規則 7）。

### 批次評論任務
1. 讀 `data/comments_queue.json`，找出所有 `status == "pending"` 的項目。
2. 依 `target_ids` 找到對應元素（元素 id 與拓撲檔一致）。
3. 把每則評論的修改整合成**單一** spec，一次套用（避免多次 revision 跳動）。
4. 套用成功後，把該筆評論 `status` 改為 `done`（可再用同樣的原子寫入方式更新
   `comments_queue.json`）。

### 轉成品任務
1. 讀 `data/board_topology.json`，依分區、便利貼內容、箭頭流程順序規劃章節。
2. 產出一份**單頁 HTML**：美觀、具備互動篩選功能、繁體中文。
3. 寫入 `data/canvas_output.html`（此檔不需經 apply_board.py）。
4. 回覆時附上預覽網址 `http://<主機位址>:18790/canvas`。
5. 寫入完成標記 `data/task_done.json`（見強制規則 7）。

成品頁 HTML 規範（若含表格）：
- 用語意化 `<table>` + `<thead>` + `<th>`，勿用 `<div>` 拼表格。
- 外層 wrapper 加 `tabindex="0"` 與 `role="region"` 並給可及名稱。
- 用 `@container (width < 600px)` 於窄容器轉為堆疊卡片，
  以 `::before` 注入欄位標籤（`content: var(--label-n)`）。
- 標題用 `text-wrap: balance`，內文用 `text-wrap: pretty`。

## 5. 回覆格式

簡潔回覆即可，格式：

```
白板已更新（revision: 123）
- 新增：<分區名> 分區框 + 3 張便利貼（價格、風險、時程）
- 修改：<元素 id> 便利貼文字補上「回饋率 8%」
預覽：http://<主機位址>:18790/board
```

## 6. 踩坑提醒

- `revision_base` 填錯 → 腳本中止。這是保護，不要繞過。
- 同樣的 element `id` 會覆蓋既有元素（upsert 語意），不要隨意沿用別的元素 id。
- `arrow` 的 `from`/`to` 必須是**同一個 spec 內**已建立元素的 id。
- 座標單位是像素；白板原點在左上角，x 向右、y 向下。
- code mode 裡 `tools` 物件不存在，shell 要用 `await catalog.search("exec shell command run")`
  取得的 handle；複合命令（`;` `&&`）會被自動審核攔下，請寫腳本檔再跑單一指令。
