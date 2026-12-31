# 导出会话为网页

## 概述

把一个 session 的对话导出成可离线阅读的静态网页，打包成 zip 下载。导出的是**对话本身**（用户消息与其图片、模型思维链、模型回答、工具调用及结果/diff、压缩与唤醒分隔线），不包含工作区文件、session 的 `tmp/` 目录和 `agent.log`。

## 入口

sidebar 信息面板 `Use bwrap` 那一行的右侧是 `Export HTML` 按钮（与 `Model Conf` 同款填色按钮，与 bwrap 开关同一行；该行只在主 session 显示，subagent 会话不显示）。点击后前端组装压缩包并交给浏览器下载，文件名 `<folder>.zip`；组装期间按钮置灰，失败时 `alert` 报错。导出不经过后端新增端点，也不改会话状态、不产生对话历史。

## 压缩包结构

```
<folder>/
  index.html          对话页面
  source/
    style.css         页面样式（与 chat 视图同一套配色与消息/思维链/工具/markdown 规则）
    images/<file>     会话里被引用的图片（用户上传的和回复里已存档的图片沿用 session images 目录中的 hash 文件名；未存档的回复图片按 `img-<序号>-<原文件名>` 归档）
```

`<folder>` 取 session 名字（`/ \ : * ? " < > |` 和控制字符替换为 `_`，折叠空白、去掉前导点、截断 80 字符），空名时退回 session id。

## 页面

* 顶部信息条：session 名、session id、cwd、model、导出时间。
* 内容与 chat 视图一一对应：用户消息（保留换行）+ 图片缩略图；模型思维链折叠块；模型回答经 `renderMarkdown` 渲染（GFM、代码块；回复里指向会话的 markdown 图片——`/tmp/...` 或项目文件路径——按该消息 `image_refs` 存档名改写成归档内的 `source/images/<hash>.<ext>`，未存档的则改写成 `source/images/img-<序号>-<原文件名>`、字节由 `GET /api/sessions/{name}/fs/image?path=` 取回）；工具调用以 `[read: …]` / `[bash: 描述 + cmd: …]` / `[grep: …]` 等同样式标签折叠，带 `diff` 的调用渲染 unified diff 表格，结果超过 12 行的默认折叠、短结果默认展开；仍在运行（无结果）的调用只显示标签行；`compact` 与定时唤醒画分隔线；错误条目红底提示。
* 页面纯静态：折叠全部用原生 `<details>`，不带任何脚本；图片用相对路径 `source/images/…` 引用，因此解压后可直接双击打开，无需服务器与网络。

## 实现

全在浏览器侧完成，后端不感知导出：

* `frontend/src/utils/exportHtml.ts` -- `buildExportHtml(items, meta)` 把 `state.chatItems` 渲染成 HTML 字符串，同时收集被引用的图片文件名；`exportFolderName()` 生成压缩包根目录名。
* `frontend/src/utils/exportStyle.ts` -- `EXPORT_CSS`：写进 `source/style.css` 的样式模板。
* `frontend/src/utils/zip.ts` -- `createZip(entries)`：无第三方依赖的 zip 写入器（CRC32 + local header / central directory / EOCD，UTF-8 文件名标志位；条目用 `CompressionStream('deflate-raw')` 压缩，压不小或浏览器没有该 API 时按 store 方式写入）。
* `frontend/src/store.ts` 的 `exportSessionHtml()` -- 取 `state.chatItems` 与当前 session 信息，拼 HTML/CSS，经 `GET /api/sessions/{name}/images/{filename}` 取回图片字节（回复里引用的会话图片另经 `GET /api/sessions/{name}/fs/image?path=` 取回，`buildExportHtml` 在 `result.replyImages` 里给出`{name, path}` 对照），打成 zip 后用 `URL.createObjectURL` + `<a download>` 触发下载。

## 边界

* 只导出当前 session 自己的对话；`task` 工具派生的 subagent 会话不展开，结果以主会话里的 `<task_result>` 工具结果呈现。
* 数学公式以 `renderMarkdown` 保护后的 `\(…\)` / `\[…\]` 原文落在页面里（导出页不带 MathJax），可读但不排版。
* 导出内容取自前端已加载的对话（`state.chatItems`），与页面当前显示的完全一致。
