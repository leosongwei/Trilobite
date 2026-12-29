# VLM 图片输入

## 开关

视觉能力是**每个模型定义**的一部分：在 `config.yaml` 的 `models` 列表里为对应模型设置：

```yaml
models:
  - name: "GPT-4o"
    model: "gpt-4o"
    api_key: "sk-xxx"
    api_url: "https://api.openai.com/v1"
    enable_vl: true
```

开启后，前端发送区会出现"📎"图片按钮。后端不会验证模型是否支持视觉，需要用户自行把 `enable_vl` 配在视觉模型上。图片按钮跟随会话当前模型实际配置的模态：前端从会话的 `model` × 模型定义列表实时派生开关状态，任何改变当前会话模型的操作（本页应用或另一窗口的模型切换经轮询同步）都会立即更新按钮可见性——切到 `enable_vl: false` 的模型后图片按钮消失，切回支持视觉的模型后重新出现。新图片仅在开启时保存；关闭期间历史中已有的图片元数据和文件保留（详见下方后端行为）。

## 格式归一化与低画质模式

发给 LLM 的 `image_url` content part 只接受 PNG / JPEG / GIF / WebP。图片保存到会话时统一做**格式归一化**：SVG 先经内置 resvg 渲染器栅格化为 PNG；其余 Pillow 可解码的格式（BMP、TIFF 等）重新编码为 PNG 与 quality-85 JPEG 中**体积更小**的一个（带透明通道的保留为 PNG）。归一化无法完成的图片（损坏数据、不可解码格式）不落盘：`read` 工具回退为按文本读取，用户上传入口返回 400 错误。

在此之上，`config.yaml` 的 `low_quality_images`（默认 `true`）开启低画质模式：归一化后的图片再统一重编码为 quality 92 的 JPEG（仅当体积更小时），显著降低 base64 请求体积。规则：

- 转码后体积反而增大（小图、压缩良好的 JPEG 等），或图片无法转码（动画 GIF、损坏数据），则保留归一化后的字节上传。
- 发生转码时，原文件以 `<hash>.orig<ext>` 形式另存在会话 `images/` 目录下作为磁盘备份；备份不被历史引用、不通过 API serve，同一原图重复上传不会产生重复备份文件。
- 存储仍按内容寻址：历史引用的是实际进入 LLM 请求的字节（转码后或原图）的哈希文件名。

该选项作用于两个图片入口：用户上传（`/message`、`/revert` 的图片附件）和 `read` 工具读到的图片。

## 图片存档：`/tmp/images`

每张落盘的图片在会话能看见的 `/tmp` 下再放一份副本，文件名与 `images/` 下完全一致（`<hash>.<ext>`，同字节），之后的轮次里可以用 `read` 把之前看到过的图再读回来（`read` 走同一条 `save_image` 路径，幂等）。落在哪由沙箱开关决定（`sandbox.session_tmp_dir`）：开启 bwrap 时是 session 自己的 `tmp/images/`（bwrap 把 `tmp/` 绑到 `/tmp`），关闭时就是**宿主真实的 `/tmp/images/`**——两种情况下模型看到的都是 `/tmp/images/<hash>.<ext>`。规则：

- 用**复制**而不是硬链接：`/tmp` 对 bash 可写，模型动过或删掉 `/tmp/images/x.png` 不能连带损坏 `images/` 里的历史原件。低画质的 `.orig<ext>` 备份不 stage。
- 写入时机在 `save_image()` 里，幂等（已存在同尺寸文件就跳过），所以用户上传（`/message`、`/revert`、subagent 转贴）与 `read` 工具读到的图片两个入口自动覆盖。
- 消息里每张图配一条自闭合标记（历史里只存 `Image` 元数据，标记由 `messages.py` 的 API 投影按 `filename` 现算）：

```
<image path="/tmp/images/abc123456789.png" original_name="Screenshot.png" mime="image/png" />
```

- `enable_vl: true`：标记是一个独立的 `text` part，**紧贴在它所指的 `image_url` part 之前**（同条消息多图也逐图对位）。
- `enable_vl: false`：不发 `image_url` part、content 保持纯字符串，标记行仍追加在消息文本之后（每图一行）——非视觉模型也知道文件在哪，怎么处理由它自己决定。
- 只有图片、没有文字的消息不生成空文本 part：`enable_vl: true` 时该条消息就是它的（标记 + `image_url`）对，`enable_vl: false` 时只有标记行。
- 系统提示词在**两种模式**下都注入 `/tmp/images` 说明段（图片存档区：可以 `read` 回来，不要往里写文件或删文件）；`IMAGE_READ_PROMPT` 与 `read` 工具的图片说明仍只跟随 `enable_vl`。
- 上下文压缩的 handoff 提示要求：对话里提到过的图片保留其 `/tmp/images/...` 路径（不转录标记、不复制图片内容）。
- 沙箱关闭时这些副本落在宿主共享的 `/tmp/images/`：文件名仍是内容哈希，不同 session 的相同图片天然复用，且 `session clean` 不会清理它（随宿主 `/tmp` 一起被系统回收）。沙箱开启时它是 session 私有的，随 session 目录一起删除。
- WI 描述里挂的图片走另一条路径（`wi_files/` + 调度时铺进 `/tmp/<hash>.<ext>`），见 `doc/product/wbs.md`。

## 回复里展示图片

模型在回复正文里写标准 markdown 图片，就能把会话里的图片展示给用户：`![caption](/tmp/chart.png)`（自己截的图、生成的图表，也包括 `/tmp/images/<hash>.<ext>` 这些已存档的图），或者项目文件夹里的图 `![caption](docs/chart.png)`（相对工作目录的路径，或它的绝对路径）。

- 解析在前端渲染层：`renderMarkdown(text, {imageSrc})`（`utils/markdown.ts`）在渲染 `<img>` 时把目标交给解析器，`TurnBlock.vue` 传的解析器查过存档表 `image_refs`（命中的走 `GET /api/sessions/{name}/images/<文件名>`，见下节）后落到 `api.ts` 的 `sessionImageSrc`——凡是不带 scheme 的路径（`/tmp/...` 与项目里的相对/绝对路径）都改写成 `GET /api/sessions/{name}/fs/image?path=<目标>`，其余目标（http 链接、data URI、锚点）原样渲染。`imageSrc` 是可选参数，文件管理器的预览等其它调用点不带它就照旧。
- `fs/image` 与文件管理器图片查看共用（`_fs_resolve`）：路径按模型看见的方式解析——`/tmp/...` 是会话的 scratch（开沙箱是会话 `tmp/`，关沙箱是宿主 `/tmp`，工作区本身在 `/tmp` 下时不做映射），其余相对路径落在工作目录、绝对路径须在工作区 / 授权目录内；越界或敏感文件 400，非图片后缀 400（白名单与文件管理器一致，SVG 带沙箱 CSP）。
- **缓存**：未存档的图片 URL 只带路径、不带内容哈希，靠所有 `/api/*` 响应的 `Cache-Control: no-store` 兜底；存档过的图片用内容哈希命名的 URL（见下节）。
- 提示词：`prompts.py` 的 `IMAGE_REPLY_PROMPT` 在 `enable_vl` 两种模式下都注入，告知模型可以这么写（`/tmp` 或项目路径）、只 serve 浏览器能显示的图片格式。
- 导出会话时这些图片一并取回写进 `source/images/`（已存档的沿用哈希文件名，未存档的按 `img-<序号>-<原文件名>`，导出页面离线也能看），见 `doc/product/export.md`。
- **尺寸上限**：正文里的图片按比例缩到**一半**——`max-width: 50%`（所在框，也就是聊天列宽的一半）与 `max-height: 50vh`，两张图各自封顶后取更受限的一边，所以两屏高的长截图缩完正好半个聊天框高、不会被拉得吞掉整屏。点击图片弹出深色遮罩看原图（点遮罩任意处关闭）。导出页的 `body` 就是正文框（`max-width: 1000px`），用的是同一套上限。

## 回复图片的存档

回复正文里的图片路径是**可变的**：同一个 `/tmp` 文件名下一轮可能被写成完全不同的字节，工作区里的图片文件也可能被改掉，同一个路径还可能被两条回复分别引用 —— 直接按路径 serve 会让历史里的旧消息显示新图。所以回复定稿时就把引用到的图片**存档**进会话的图片文件夹：

- 回合流式结束后（工具还没跑之前，`Agent._archive_turn_images`）扫描回复正文里的 markdown 图片目标，凡是指向**存在**的栅格图（png / jpg / jpeg / gif / webp）——本会话 `/tmp` 下的，或工作区 / 授权目录内的——就把它拷进会话的 `images/`（`image_storage.archive_reply_images`）。存储仍是内容寻址（`<sha256前12位>.<ext>`，必要时归一化为 API 支持的格式）：字节相同就复用已有文件，不同就得到新文件名。
- 消息记住这次解析的结果：`ModelMessage.image_refs` = `{"docs/chart.png": "<hash>.<ext>"}`（键是回复里写的那个目标原样）。它存在 `history.json`、投影给前端（`image_refs`），但**不进 API 投影** —— 模型看到的正文仍是它自己写的路径。
- 前端渲染回复的 markdown 图片时先查这张表（`TurnBlock.vue`）：命中就指向 `GET /api/sessions/{name}/images/{文件名}`（`api.ts` 的 `sessionImageUrl`），否则走 `fs/image` 端点。哈希命名的 URL 内容不变即 URL 不变、内容变了 URL 必变，所以浏览器缓存永远不会把旧图当新图显示，重新渲染老消息也仍是当时的图片。
- **实时视图**：存档发生在回合定稿的瞬间，随后 agent 广播 `turn_images` 事件（`image_refs`），流式中的这一回合立刻切到存档 URL。
- 找不到文件、越出会话可访问的目录（工作区 + 授权目录 + 本会话 `/tmp`）、非图片、超限或无法归一化的目标直接跳过，那个引用继续走 `fs/image` 端点（此时靠所有 `/api/*` 响应的 `Cache-Control: no-store` 避免命中旧图）。旧历史里没有 `image_refs` 的消息同理。
- 导出：存档过的回复图片按普通附件处理（归档名就是它的哈希文件名），未存档的走 `fs/image` 抓取。

## 前端行为

- 点击按钮可多选图片（`accept="image/*"`）。
- 在输入框里直接粘贴剪切板中的图片也能添加到附件列表。
- 选中图片在输入框下方显示缩略图，可单独删除。
- 发送时把图片转成 base64 `data_url`，随消息一起 POST 到 `/api/sessions/{id}/message`。
- 已发送的消息里，图片显示在文字下方（换行）。
- 编辑重发带图消息时，编辑区展示原图缩略图：可删除任一旧图、可新上传追加（"+" 按钮或直接在编辑框内 Ctrl+V 粘贴剪切板图片）；确认后按列表保存（保留的旧图以文件名引用，无需重传字节）。编辑对话框仅在当前模型支持视觉时提供上传入口。
- 点击消息中的图片会弹出深色遮罩层，居中显示大图；点击遮罩背景或按 `Esc` 关闭，右上角有 ✕ 按钮。
- 仅主 session（非 subagent）显示图片按钮；**运行中（steering）同样可用**（按钮不置灰、粘贴照样收图）。

## 后端行为

- `/api/sessions/{id}/message` 接收 `message` 和可选的 `images` 数组；附件保存与 `enable_vl` 判断在 start / steer 两条路径上共用——运行中发送即 steering，图片随这条 user 消息一起进历史（`steer()` 与 `start()` 同形），下一个 turn 的模型就能看到。压缩期间到达的带图 steering 被 re-append 到 compact marker 之后时，图片一并保留。
- 图片写入 `sessions/<id>/images/<hash>.ext`，`hash` 是文件内容 SHA256 的前 12 位十六进制字符。
- `UserMessage` 保存 `Image` 元数据，历史文件只引用文件名，不内嵌 base64。
- `History.get_api_messages(image_dir=..., enable_vl=...)` 在构造 LLM 请求时把图片编码为 OpenAI 兼容的 `image_url` content part（每张图前面另有一条 `<image path=.../>` 标记，见下节）。
- 当 `enable_vl` 被关闭后（配置里该模型未开启，或会话切换到 `enable_vl: false` 的模型），新的图片附件不会被保存，已存在历史中的图片元数据和文件也**不会被删除**，发送给 LLM 的请求里只有图片路径标记、没有 `image_url` content part，从而可以在非视觉模型上继续对话。
- `read` 工具读到图片文件时，先把图片归一化为 API 支持的栅格格式（SVG 栅格化为 PNG，其余格式重编码为 PNG/JPEG），存入 `sessions/<id>/images/<hash>.ext`，并返回 `<image filename="..." original_name="..." mime="..." modified="..." />` 标记。该图片会被挂到触发这次工具调用的 user 消息上，下轮 LLM 请求时模型就能看到这张图。无法归一化的文件按文本读取。
- 只有会话当前模型的 `enable_vl: true` 时，系统提示词和 `read` 工具定义才会包含图片相关的说明（切换模型的瞬间，agent 会重建系统提示词并更新历史首条 system 消息）。`enable_vl: false` 时 `read` 只 advertised 为文本读取工具，避免纯文本模型幻觉自己能读图。
- 图片通过 `/api/sessions/{id}/images/{filename}` 读取。
- 编辑重发（`POST /revert`）携带图片载荷：`keep_images` 列出编辑后保留的旧附件文件名（未列出的即被删除），`images` 为新上传的附件（与 `/message` 同形状）。保存同样走内容寻址，同一张图重复上传不占额外空间。

## 相关代码

| 文件 | 说明 |
|------|------|
| `src/trilobite/config.py` | `enable_vl`、`low_quality_images` 默认配置 |
| `src/trilobite/image_storage.py` | `save_image` 存储、`archive_scratch_images`（回复引用图片的存档）、`normalize_image` 格式归一化（resvg 栅格化 / PNG-JPEG 择优压缩）、`transcode_image` quality-92 JPEG 转码 |
| `src/trilobite/messages.py` | `Image` 类、`UserMessage` 图文支持 |
| `src/trilobite/history.py` | `get_api_messages` 带 `image_dir` 参数 |
| `src/trilobite/agent.py` | `start()`/`revert()` 接收图片、`attach_subscriber` 透传 `enable_vl` |
| `src/trilobite/server.py` | 图片上传、图片读取 endpoint |
| `frontend/src/components/ChatInput.vue` | 图片按钮与上传 |
| `frontend/src/components/UserMessage.vue` | 图片渲染与编辑增减 |
| `frontend/src/store.ts` | 图片元数据透传、`turn_images` 事件写入 `imageRefs`；`enableVl` 由会话模型 × 模型列表派生 |
