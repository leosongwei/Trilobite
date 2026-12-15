# 清理旧 session

## 概述

session 目录只增不减，`images/`、`history.json` 与 `tmp/` 会一直占着磁盘。sidebar 标题行（主题切换旁边）有一个垃圾桶图标按钮，点击打开 `Session clean` 悬浮小窗：统计所有 session 占用的总大小，并按"最后活动时间"批量删除旧 session。

删除是不可逆转的：点 `Remove` 会先弹出警告确认，确认后才真正落盘删除。

## 入口与布局

`SessionCleanDialog.vue`（`SessionSidebar` 标题行的垃圾桶图标打开，`ms-delete`），一个居中的小悬浮窗：

```
Session clean    x
-------------------
Session file total disk usage: 1.23 GB
Remove sessions older than:
[30] [days ▾]
[Remove]
```

* **总占用**：每次**打开**窗口都重新统计（前端不看缓存），统计完成前显示 `Calculating…`；失败显示 `Unavailable`。
* **时间条件**：标签单独一行，数字输入框 + 单位下拉框（`days` / `months`）并排在同一行（不换行）；按**最后活动时间**计算，数字非法（非正整数）时 `Remove` 按钮禁用。
* **确认**：`Remove` 先弹窗内警告（`Irreversible operation`：将被删除的会话连同历史、图片与 subagent 子会话一起永久消失，不可恢复），`Cancel` 返回，`Delete permanently` 才发删除请求。删除完成后窗口内显示结果（删除数量 + 被跳过的数量），并重新统计总占用。
* 关闭后不保留统计结果，下次打开重新计算。

## 后端 API

| 方法 | 路径 | 用途 |
|---|---|---|
| GET | `/api/sessions/disk-usage` | 统计 `get_sessions_dir()` 下所有文件的总字节数 |
| POST | `/api/sessions/cleanup` | 按最后活动时间批量删除旧 session |

### GET /api/sessions/disk-usage

每次请求**起一个子进程**（`asyncio.create_subprocess_exec(sys.executable, -c <os.walk 脚本> <sessions_dir>)`）统计并打印总字节数，统计在当前事件循环上异步等待，不阻塞 SSE 心跳与其它会话；不走 bwrap 沙箱。

```json
{ "bytes": 1326544896 }
```

子进程失败返回 500。

### POST /api/sessions/cleanup

请求体 `{ "amount": 30, "unit": "day" }`；`unit` 只接受 `day` / `month`，`amount` 必须是 ≥ 1 的整数，否则 400。`month` 按**日历月**回退（目标月天数不足时把日钳到月末）。

```json
{ "status": "ok", "removed": ["<session id>", "..."], "skipped": 1 }
```

* 最后活动时间 = `history.json` 的 mtime（每次 run 结束写入），从未发过消息的 session 回退到 `created_at`（与 `GET /api/sessions` 的 `updated_at` 同一函数 `_session_last_activity`）。
* **跳过**（计入 `skipped`）：正在运行（`agent.is_running()`）的、`sleep_until` 挂起中的、以及 WBS 角色会话但当前 work item 未完成（`CLS`/`CAN` 之外）的。
* 删除沿用单删（`DELETE /api/sessions/{name}`）的同一条路径 `_delete_session_tree`：级联删除 subagent 子会话、从 `agents` 摘掉实例、`timer_service.remove_session`；`removed` 列出实际删掉的全部 session id（含级联掉的子会话）。已作为子会话级联删掉的目录不再重复删除。
* group 频道 / group 成员（`mode: "group"`、`subagent_type: "group"`）不是应用提供的 session，不参与清理。
* WBS lane 映射在删除前一并 `drop_lane_session`。

## 前端改动

* `frontend/src/components/SessionCleanDialog.vue` — 悬浮窗（`open` prop + `close` emit，样式沿用 `model-modal` 那套遮罩/面板变量）；确认层是窗内绝对定位的第二层。
* `SessionSidebar.vue` — 标题行右侧 `.title-actions` 里两个 icon 按钮：垃圾桶（`ms-delete`）与主题切换。
* `api.ts` — `getSessionsDiskUsage()`、`cleanupSessions(amount, unit)`。
* `store.ts` — `cleanupSessions`：调用后端，若当前打开的 session 在 `removed` 里则清空当前会话状态（与 `deleteSession` 共用 `clearCurrentSession`），随后 `loadSessions()` 刷新列表。
* `public/icons.json` + `src/icons.css` — 新增 `delete`（`e872`）图标。子集字体是 gitignore 的产物：`frontend/scripts/check-material-icons.py`（`npm run dev`/`build` 的 pre 钩子）在 `icons.json` 与字体的 fingerprint 不一致时自动重跑 `fetch-material-icons.sh` 重新生成，避免新图标渲染成 tofu；字体 URL 的 `?v=` 查询串随重新生成递增，让浏览器丢弃缓存。

## 边界情况

| 情况 | 行为 |
|---|---|
| 没有任何旧 session | `removed: []`，窗口提示 `No sessions removed.` |
| 旧 session 正在运行 / 挂起中 | 跳过，计入 `skipped` |
| 旧 session 是 WBS lane 且 WI 未完成 | 跳过，计入 `skipped` |
| 父会话被删、子会话还很新 | 子会话随父级联一并删除 |
| 只有子会话超过阈值 | 只删该子会话，父会话保留 |
| 当前打开的 session 被删掉 | 前端清空当前会话，回到未选中状态 |
| `amount` 非正整数 / `unit` 非 day\|month | 400，前端显示错误信息 |
| 会话目录很大 | 统计在子进程里跑，异步等待，不阻塞事件循环 |
